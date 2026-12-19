"""Orchestrator — coordinates the full tutorial generation pipeline."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from tutorial_genesys.agents.researcher import Researcher, ResearchError
from tutorial_genesys.agents.writer import Writer
from tutorial_genesys.agents.illustrator import Illustrator
from tutorial_genesys.agents.reviewer import Reviewer
from tutorial_genesys.agents.publisher import Publisher
from tutorial_genesys.integration.claude_cli_client import ClaudeAuthError, ClaudeCLIError
from tutorial_genesys.delivery.latest import clear_latest, write_latest
from tutorial_genesys.integration.topic_selector import TopicSelector, TopicCandidate
from tutorial_genesys.integration.hunter_client import HunterTutorial
from tutorial_genesys.models.tutorial_content import TutorialContent
from tutorial_genesys.models.research_brief import ResearchBrief
from tutorial_genesys.models.review_report import ReviewReport
from tutorial_genesys.models.publish_manifest import PublishManifest

logger = logging.getLogger(__name__)


@dataclass
class GenerationResult:
    """Result of a single tutorial generation."""
    topic: str
    brief: ResearchBrief | None = None
    tutorial: TutorialContent | None = None
    review: ReviewReport | None = None
    manifest: PublishManifest | None = None
    html: str = ""
    success: bool = False
    error: str = ""
    error_kind: str = ""  # auth | llm | research | no_concepts | too_short | quality | other


@dataclass
class PipelineResult:
    """Result of a full pipeline run."""
    results: list[GenerationResult] = field(default_factory=list)
    fatal_error: str = ""
    fatal_kind: str = ""
    latest_file: str = ""

    @property
    def successful(self) -> list[GenerationResult]:
        return [r for r in self.results if r.success]

    @property
    def exit_code(self) -> int:
        """Non-zero when nothing was generated or the run aborted on an error."""
        if self.fatal_error:
            return 2
        if self.results and not self.successful:
            return 1
        return 0

    @property
    def failed(self) -> list[GenerationResult]:
        return [r for r in self.results if not r.success]


class Orchestrator:
    """Runs the full tutorial generation pipeline."""

    def __init__(self) -> None:
        self.topic_selector = TopicSelector()
        self.researcher = Researcher()
        self.writer = Writer()
        self.illustrator = Illustrator()
        self.reviewer = Reviewer()
        self.publisher = Publisher()

    async def run(
        self, max_tutorials: int = 3, deploy: bool | None = None
    ) -> PipelineResult:
        """Execute the full pipeline: select → research → write → review → publish.

        1. Select top topics from Tutorial Hunter
        2. For each topic: research → write → review → publish
        3. Only publish if review score >= 70
        4. Auto-deploy to ai-evolution.com.au when PULSE_API_KEY is configured,
           unless deploy is explicitly False
        """
        from tutorial_genesys.config.settings import get_settings
        if deploy is None:
            deploy = bool(get_settings().pulse_api_key)
            if deploy:
                logger.info("PULSE_API_KEY detected — production deployment enabled")
        logger.info("=== Tutorial Genesys Pipeline Starting ===")
        logger.info("Deploy mode: %s", "ON" if deploy else "OFF (local only)")
        pipeline_result = PipelineResult()
        output_dir = get_settings().output_path
        clear_latest(output_dir)  # a failed run must never leave last run's file behind

        # Step 0: fail fast on auth/backend problems instead of reporting "no concepts"
        try:
            self.researcher.client.preflight(self.researcher.model)
        except ClaudeCLIError as e:
            kind = "auth" if isinstance(e, ClaudeAuthError) else "llm"
            pipeline_result.fatal_error = str(e)
            pipeline_result.fatal_kind = kind
            logger.error("LLM preflight failed (%s): %s", kind, e)
            if kind == "auth":
                logger.error(
                    "Fix: run `claude login`, set CLAUDE_CODE_OAUTH_TOKEN (`claude setup-token`) "
                    "or set ANTHROPIC_API_KEY."
                )
            return pipeline_result

        # Step 1: Select topics
        logger.info("Step 1: Selecting topics from Tutorial Hunter...")
        candidates = await self.topic_selector.select_topics(max_topics=max_tutorials)
        if not candidates:
            logger.warning("No topics selected. Pipeline ending early.")
            pipeline_result.fatal_error = "No topics selected from Tutorial Hunter"
            pipeline_result.fatal_kind = "no_topics"
            return pipeline_result

        # Step 2-5: Generate each tutorial
        for i, candidate in enumerate(candidates, 1):
            logger.info(
                "=== Generating tutorial %d/%d: %s ===",
                i, len(candidates), candidate.topic[:50],
            )
            result = self._generate_one(candidate, deploy=deploy)
            pipeline_result.results.append(result)
            if result.error_kind == "auth":
                pipeline_result.fatal_error = result.error
                pipeline_result.fatal_kind = "auth"
                logger.error("Authentication failed mid-run; aborting remaining topics")
                break

        latest = write_latest(
            output_dir,
            [(r.tutorial, r.html) for r in pipeline_result.successful if r.tutorial],
        )
        if latest:
            pipeline_result.latest_file = str(latest)
            logger.info("Wrote %s", latest)

        logger.info(
            "=== Pipeline Complete: %d successful, %d failed ===",
            len(pipeline_result.successful), len(pipeline_result.failed),
        )
        return pipeline_result

    def _generate_one(
        self, candidate: TopicCandidate, deploy: bool = False
    ) -> GenerationResult:
        """Generate a single tutorial through all stages."""
        result = GenerationResult(topic=candidate.topic)

        try:
            # Research
            logger.info("  [1/4] Researching...")
            brief = self.researcher.research(
                topic=candidate.topic,
                source_tutorials=candidate.source_tutorials,
            )
            result.brief = brief

            if not brief.concepts:
                result.error = "Research produced no concepts"
                result.error_kind = "no_concepts"
                logger.warning("  Research failed: no concepts")
                return result

            # Write
            logger.info("  [2/4] Writing tutorial...")
            tutorial = self.writer.write(brief)
            result.tutorial = tutorial

            if tutorial.word_count < 500:
                result.error = f"Tutorial too short ({tutorial.word_count} words)"
                result.error_kind = "too_short"
                logger.warning("  Writing failed: too short")
                return result

            # Review
            logger.info("  [3/4] Reviewing...")
            review = self.reviewer.review(tutorial)
            result.review = review
            tutorial = self.reviewer.apply_suggestions(tutorial, review)
            result.tutorial = tutorial

            # Publish
            logger.info("  [4/4] Publishing...")
            html = self.publisher.render(tutorial)
            result.html = html
            if deploy:
                manifest = self.publisher.deploy_to_pulse(tutorial, html)
            else:
                manifest = self.publisher.save_local(tutorial, html)
            result.manifest = manifest

            if review.overall_score >= 70:
                result.success = True
                logger.info(
                    "  Tutorial generated successfully: '%s' (score: %d, deploy: %s)",
                    tutorial.title, review.overall_score, manifest.deploy_status,
                )
            else:
                result.error = f"Review score too low ({review.overall_score})"
                result.error_kind = "quality"
                logger.warning(
                    "  Tutorial below quality threshold: score=%d",
                    review.overall_score,
                )

        except ClaudeAuthError as e:
            result.error, result.error_kind = str(e), "auth"
            logger.error("  Authentication failed: %s", e)
        except ClaudeCLIError as e:
            result.error, result.error_kind = str(e), "llm"
            logger.error("  LLM call failed: %s", e)
        except ResearchError as e:
            result.error, result.error_kind = str(e), "research"
            logger.error("  Research failed: %s", e)
        except Exception as e:
            result.error, result.error_kind = str(e), "other"
            logger.error("  Generation failed: %s", e)

        return result

    async def generate_single(
        self,
        topic: str,
        source_tutorials: list[HunterTutorial] | None = None,
        deploy: bool = False,
    ) -> GenerationResult:
        """Generate a single tutorial for a specific topic."""
        from tutorial_genesys.integration.hunter_client import HunterClient

        if source_tutorials is None:
            client = HunterClient()
            all_tutorials = await client.get_top_tutorials(limit=50)
            source_tutorials = [
                t for t in all_tutorials if topic.lower() in t.topic.lower()
            ]

        candidate = TopicCandidate(
            topic=topic,
            source_tutorials=source_tutorials or [],
            avg_quality=0,
            avg_trending=0,
            tutorial_potential=0,
        )
        return self._generate_one(candidate, deploy=deploy)
