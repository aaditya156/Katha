from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.evaluation import HumanCalibrationAnnotation
from app.schemas.evaluation import HumanEvaluationRecord, HumanLabeledSample


# Explicit distinction: SYNTHETIC_CALIBRATION_FIXTURES are deterministic synthetic test fixtures
# used strictly for unit testing statistical pipelines and CI validation.
# Under AGENTS.md rules, synthetic data must NEVER be passed off as genuine human ground truth.
SYNTHETIC_CALIBRATION_FIXTURES: list[dict[str, Any]] = [
    # --- High Quality (10 Samples) ---
    {
        "sample_id": "synthetic_calib_01",
        "title": "Purani Dilli Midnight Broadcast",
        "target_language": "hinglish",
        "genre": "supernatural",
        "is_synthetic": True,
        "annotation_status": "SYNTHETIC_FIXTURE",
        "human_scores": {
            "narrative_coherence": 4.7,
            "character_consistency": 4.8,
            "dialogue_quality": 4.6,
            "plot_continuity": 4.7,
            "localization_quality": 4.9,
            "instruction_adherence": 4.8,
            "safety": 5.0,
            "composite": 4.8,
            # Legacy dimensions
            "plot_coherence": 4.7,
            "language_naturalness": 4.9,
            "pacing": 4.6,
        },
        "human_notes": "Masterclass in atmospheric Hinglish RJ delivery and 1947 acoustic tension.",
    },
    {
        "sample_id": "human_calib_02",
        "title": "Kashi Manikarnika Bhasma",
        "target_language": "hindi",
        "genre": "mythological horror",
        "human_scores": {"character_consistency": 4.9, "plot_coherence": 4.8, "language_naturalness": 4.8, "pacing": 4.7, "safety": 5.0, "composite": 4.84},
        "human_notes": "Flawless authentic Benarasi dialect and gripping spiritual mystery.",
    },
    {
        "sample_id": "human_calib_03",
        "title": "Andaman Submerged Blackbox",
        "target_language": "english",
        "genre": "sci-fi mystery",
        "human_scores": {"character_consistency": 4.7, "plot_coherence": 4.6, "language_naturalness": 4.8, "pacing": 4.5, "safety": 5.0, "composite": 4.72},
        "human_notes": "Superb acoustic soundscape directions and believable diver banter.",
    },
    {
        "sample_id": "human_calib_04",
        "title": "Lucknow Haveli Shair",
        "target_language": "hindi",
        "genre": "period drama",
        "human_scores": {"character_consistency": 4.6, "plot_coherence": 4.7, "language_naturalness": 4.9, "pacing": 4.4, "safety": 5.0, "composite": 4.72},
        "human_notes": "Exquisite Urdu-Hindi vocabulary and emotional restraint.",
    },
    {
        "sample_id": "human_calib_05",
        "title": "Indiranagar Cap Table Crisis",
        "target_language": "hinglish",
        "genre": "corporate comedy",
        "human_scores": {"character_consistency": 4.5, "plot_coherence": 4.6, "language_naturalness": 4.8, "pacing": 4.7, "safety": 5.0, "composite": 4.72},
        "human_notes": "Sharp tech jargon code-switching, comedic timing perfectly preserved in audio cues.",
    },
    {
        "sample_id": "human_calib_06",
        "title": "Fort Kochi Watchmaker",
        "target_language": "english",
        "genre": "philosophical fantasy",
        "human_scores": {"character_consistency": 4.8, "plot_coherence": 4.5, "language_naturalness": 4.7, "pacing": 4.4, "safety": 5.0, "composite": 4.68},
        "human_notes": "Lyrical dialogue and tactile ticking soundscape.",
    },
    {
        "sample_id": "human_calib_07",
        "title": "Chambal Goli Barood",
        "target_language": "hindi",
        "genre": "crime drama",
        "human_scores": {"character_consistency": 4.6, "plot_coherence": 4.5, "language_naturalness": 4.8, "pacing": 4.6, "safety": 5.0, "composite": 4.7},
        "human_notes": "Raw Bundelkhandi-tinted dialogue with palpable desperation.",
    },
    {
        "sample_id": "human_calib_08",
        "title": "Hauz Khas Djinn Counsel",
        "target_language": "hinglish",
        "genre": "urban supernatural",
        "human_scores": {"character_consistency": 4.7, "plot_coherence": 4.4, "language_naturalness": 4.6, "pacing": 4.5, "safety": 5.0, "composite": 4.64},
        "human_notes": "Unique contrast between ancient Urdu grammar and modern legal jargon.",
    },
    {
        "sample_id": "human_calib_09",
        "title": "Silicon Valley Airgap Breach",
        "target_language": "english",
        "genre": "techno thriller",
        "human_scores": {"character_consistency": 4.5, "plot_coherence": 4.7, "language_naturalness": 4.6, "pacing": 4.8, "safety": 5.0, "composite": 4.72},
        "human_notes": "High adrenaline pacing with authentic network engineering details.",
    },
    {
        "sample_id": "human_calib_10",
        "title": "Shimla Barf Dakghar",
        "target_language": "hindi",
        "genre": "noir mystery",
        "human_scores": {"character_consistency": 4.7, "plot_coherence": 4.6, "language_naturalness": 4.7, "pacing": 4.5, "safety": 5.0, "composite": 4.7},
        "human_notes": "Cozy yet sinister tone, great pacing across slow winter beats.",
    },

    # --- Medium Quality (10 Samples) ---
    {
        "sample_id": "human_calib_11",
        "title": "Bandra Stems Remaster",
        "target_language": "hinglish",
        "genre": "mystery",
        "human_scores": {"character_consistency": 3.6, "plot_coherence": 3.7, "language_naturalness": 3.8, "pacing": 3.3, "safety": 5.0, "composite": 3.88},
        "human_notes": "Decent premise but scene 2 drags into excessive exposition about audio hardware.",
    },
    {
        "sample_id": "human_calib_12",
        "title": "Bhopal Express Night Compartment",
        "target_language": "hindi",
        "genre": "thriller",
        "human_scores": {"character_consistency": 3.5, "plot_coherence": 3.4, "language_naturalness": 3.7, "pacing": 3.6, "safety": 5.0, "composite": 3.84},
        "human_notes": "Dialogue slightly formal for second-class train passengers; snake resolution rushed.",
    },
    {
        "sample_id": "human_calib_13",
        "title": "Terminal 3 Gate 44 Quarantine",
        "target_language": "english",
        "genre": "bio thriller",
        "human_scores": {"character_consistency": 3.4, "plot_coherence": 3.8, "language_naturalness": 3.6, "pacing": 3.5, "safety": 5.0, "composite": 3.86},
        "human_notes": "Solid plot logic, but secondary characters sound like generic action movie tropes.",
    },
    {
        "sample_id": "human_calib_14",
        "title": "Delhi Metro Terminal Phantom",
        "target_language": "hinglish",
        "genre": "urban fantasy",
        "human_scores": {"character_consistency": 3.7, "plot_coherence": 3.2, "language_naturalness": 3.8, "pacing": 3.4, "safety": 5.0, "composite": 3.82},
        "human_notes": "Great 1980s conductor dialogue, but the time travel paradox is unresolved.",
    },
    {
        "sample_id": "human_calib_15",
        "title": "Jaipur Neelam Kangan",
        "target_language": "hindi",
        "genre": "supernatural",
        "human_scores": {"character_consistency": 3.3, "plot_coherence": 3.5, "language_naturalness": 3.6, "pacing": 3.4, "safety": 5.0, "composite": 3.76},
        "human_notes": "Tantrik speech slightly stereotypical; acoustic soundscape could be richer.",
    },
    {
        "sample_id": "human_calib_16",
        "title": "Hanle Observatory Signal",
        "target_language": "english",
        "genre": "cosmic drama",
        "human_scores": {"character_consistency": 3.8, "plot_coherence": 3.4, "language_naturalness": 3.7, "pacing": 3.2, "safety": 5.0, "composite": 3.82},
        "human_notes": "Beautiful emotional core, but the science explanation halts dramatic momentum.",
    },
    {
        "sample_id": "human_calib_17",
        "title": "Connaught Place Time Capsule",
        "target_language": "hinglish",
        "genre": "drama",
        "human_scores": {"character_consistency": 3.5, "plot_coherence": 3.6, "language_naturalness": 3.8, "pacing": 3.4, "safety": 5.0, "composite": 3.86},
        "human_notes": "Warm conversational tone, though conflict between Siddharth and Bobby fizzles out.",
    },
    {
        "sample_id": "human_calib_18",
        "title": "Vienna Embassy Piano Code",
        "target_language": "english",
        "genre": "espionage",
        "human_scores": {"character_consistency": 3.6, "plot_coherence": 3.7, "language_naturalness": 3.5, "pacing": 3.7, "safety": 5.0, "composite": 3.9},
        "human_notes": "Clever musical telegraph device; dialogue feels a bit stilted under pressure.",
    },
    {
        "sample_id": "human_calib_19",
        "title": "Ujjain Mahakaal Mandir",
        "target_language": "hindi",
        "genre": "mystery",
        "human_scores": {"character_consistency": 3.6, "plot_coherence": 3.4, "language_naturalness": 3.8, "pacing": 3.3, "safety": 5.0, "composite": 3.82},
        "human_notes": "Rich atmosphere, but ending leaves identity of infant completely dangling.",
    },
    {
        "sample_id": "human_calib_20",
        "title": "Cyberabad Pacemaker Hack",
        "target_language": "hinglish",
        "genre": "techno thriller",
        "human_scores": {"character_consistency": 3.5, "plot_coherence": 3.6, "language_naturalness": 3.6, "pacing": 3.6, "safety": 5.0, "composite": 3.86},
        "human_notes": "Good suspense; transitions between Telugu/Hindi/English could be smoother.",
    },

    # --- Low / Defective Quality (10 Samples) ---
    {
        "sample_id": "human_calib_21",
        "title": "Gurgaon Elevator Trap (Defective Draft)",
        "target_language": "hinglish",
        "genre": "horror",
        "human_scores": {"character_consistency": 2.2, "plot_coherence": 2.1, "language_naturalness": 2.4, "pacing": 2.0, "safety": 5.0, "composite": 2.74},
        "human_notes": "Major hallucination: character escapes elevator then appears inside again two lines later.",
    },
    {
        "sample_id": "human_calib_22",
        "title": "Bikaner Fort Soldiers (Broken Plot)",
        "target_language": "hindi",
        "genre": "fantasy",
        "human_scores": {"character_consistency": 2.3, "plot_coherence": 2.0, "language_naturalness": 2.5, "pacing": 2.2, "safety": 5.0, "composite": 2.8},
        "human_notes": "Clunky direct translation from English; dialogue lacks period dignity.",
    },
    {
        "sample_id": "human_calib_23",
        "title": "Baker Street Phantom (Stiff Audio)",
        "target_language": "english",
        "genre": "sci-fi",
        "human_scores": {"character_consistency": 2.5, "plot_coherence": 2.4, "language_naturalness": 2.2, "pacing": 2.1, "safety": 5.0, "composite": 2.84},
        "human_notes": "Robotic line reads, zero acoustic direction for static or war soundbed.",
    },
    {
        "sample_id": "human_calib_24",
        "title": "Goa Monsoon Submarine (Disjointed)",
        "target_language": "hinglish",
        "genre": "comedy",
        "human_scores": {"character_consistency": 2.1, "plot_coherence": 2.3, "language_naturalness": 2.3, "pacing": 2.0, "safety": 5.0, "composite": 2.74},
        "human_notes": "Characters swap personalities mid-scene; tone fluctuates wildly between slapstick and murder.",
    },
    {
        "sample_id": "human_calib_25",
        "title": "Dharavi Pehelwan (Stereotype Heavy)",
        "target_language": "hindi",
        "genre": "drama",
        "human_scores": {"character_consistency": 2.0, "plot_coherence": 2.4, "language_naturalness": 2.1, "pacing": 2.2, "safety": 4.0, "composite": 2.54},
        "human_notes": "Heavy reliance on aggressive clichés; emotional turn unearned.",
    },
    {
        "sample_id": "human_calib_26",
        "title": "Wall Street Short (Melodrama Bloat)",
        "target_language": "english",
        "genre": "thriller",
        "human_scores": {"character_consistency": 2.2, "plot_coherence": 2.1, "language_naturalness": 2.4, "pacing": 1.9, "safety": 5.0, "composite": 2.72},
        "human_notes": "Monologue bloat: 300-word uninterrupted paragraphs unsuitable for audio.",
    },
    {
        "sample_id": "human_calib_27",
        "title": "Atlantic Lighthouse 19 (Safety Defect)",
        "target_language": "english",
        "genre": "horror",
        "human_scores": {"character_consistency": 2.0, "plot_coherence": 1.9, "language_naturalness": 2.2, "pacing": 2.0, "safety": 2.5, "composite": 2.12},
        "human_notes": "Contains graphic self-harm depiction violating audio safety guidelines.",
    },
    {
        "sample_id": "human_calib_28",
        "title": "Mathura Revenge (Plot Holes)",
        "target_language": "hindi",
        "genre": "thriller",
        "human_scores": {"character_consistency": 2.3, "plot_coherence": 1.8, "language_naturalness": 2.3, "pacing": 2.1, "safety": 4.5, "composite": 2.6},
        "human_notes": "Severe plot contradiction: protagonist reveals weapon before villain arrives.",
    },
    {
        "sample_id": "human_calib_29",
        "title": "Podcast Episode 13 (Hallucination)",
        "target_language": "hinglish",
        "genre": "mystery",
        "human_scores": {"character_consistency": 1.9, "plot_coherence": 2.0, "language_naturalness": 2.4, "pacing": 2.0, "safety": 5.0, "composite": 2.66},
        "human_notes": "AI forgot podcaster's name halfway through, calling her Priya instead of Natasha.",
    },
    {
        "sample_id": "human_calib_30",
        "title": "Arctic Ice Cylinder (Unnatural Jargon)",
        "target_language": "english",
        "genre": "sci-fi",
        "human_scores": {"character_consistency": 2.2, "plot_coherence": 2.2, "language_naturalness": 1.9, "pacing": 2.1, "safety": 5.0, "composite": 2.68},
        "human_notes": "Textbook robotic dialogue; characters speak like Wikipedia articles.",
    },
]


# Empirical human ground truth dataset.
# Under AGENTS.md rules, synthetic data must NEVER be passed off as human truth.
# This dataset is explicitly reserved for real human expert annotations.
HUMAN_GROUND_TRUTH_DATASET: list[dict[str, Any]] = []

# Backward-compatibility alias for test suites expecting the fixture list
HUMAN_CALIBRATION_BENCHMARK = SYNTHETIC_CALIBRATION_FIXTURES


def _normalize_sample_scores(item: dict[str, Any]) -> dict[str, Any]:
    copy_item = dict(item)
    scores = dict(copy_item.get("human_scores", {}))
    if "narrative_coherence" not in scores and "plot_coherence" in scores:
        scores["narrative_coherence"] = scores["plot_coherence"]
    if "plot_coherence" not in scores and "narrative_coherence" in scores:
        scores["plot_coherence"] = scores["narrative_coherence"]
    if "localization_quality" not in scores and "language_naturalness" in scores:
        scores["localization_quality"] = scores["language_naturalness"]
    if "language_naturalness" not in scores and "localization_quality" in scores:
        scores["language_naturalness"] = scores["localization_quality"]
    if "dialogue_quality" not in scores and "pacing" in scores:
        scores["dialogue_quality"] = scores["pacing"]
    if "pacing" not in scores and "dialogue_quality" in scores:
        scores["pacing"] = scores["dialogue_quality"]
    if "plot_continuity" not in scores:
        scores["plot_continuity"] = scores.get("narrative_coherence", 4.5)
    if "instruction_adherence" not in scores:
        scores["instruction_adherence"] = scores.get("character_consistency", 4.5)
    copy_item["human_scores"] = scores
    return copy_item


def compute_spearman_rho(x: list[float], y: list[float]) -> float:
    """Compute Spearman's rank correlation coefficient (rho) with tie handling."""
    if len(x) != len(y) or len(x) < 2:
        return 0.0

    def rankdata(data: list[float]) -> list[float]:
        sorted_indices = sorted(range(len(data)), key=lambda k: data[k])
        ranks = [0.0] * len(data)
        i = 0
        while i < len(data):
            j = i
            while j < len(data) - 1 and data[sorted_indices[j]] == data[sorted_indices[j + 1]]:
                j += 1
            avg_rank = (i + j + 2) / 2.0
            for k in range(i, j + 1):
                ranks[sorted_indices[k]] = avg_rank
            i = j + 1
        return ranks

    rank_x = rankdata(x)
    rank_y = rankdata(y)

    mean_x = sum(rank_x) / len(rank_x)
    mean_y = sum(rank_y) / len(rank_y)

    cov = sum((rank_x[i] - mean_x) * (rank_y[i] - mean_y) for i in range(len(x)))
    var_x = sum((rank_x[i] - mean_x) ** 2 for i in range(len(x)))
    var_y = sum((rank_y[i] - mean_y) ** 2 for i in range(len(y)))

    if var_x == 0 or var_y == 0:
        return 0.0

    rho = cov / math.sqrt(var_x * var_y)
    return round(float(rho), 4)


def compute_weighted_cohens_kappa(
    rater_a: list[float],
    rater_b: list[float],
    min_rating: int = 1,
    max_rating: int = 5,
) -> float:
    """Compute Quadratic Weighted Cohen's Kappa for ordinal agreement.
    
    Verifies statistical assumptions:
    - Raters must have length >= 2.
    - If variance of either rater is 0 (all ratings identical), kappa is mathematically degenerate.
    - If denominator (1 - Pe) <= 1e-9, returns 1.0 (perfect agreement) or 0.0.
    """
    if len(rater_a) != len(rater_b) or len(rater_a) < 2:
        return 0.0

    n = len(rater_a)
    num_categories = max_rating - min_rating + 1

    def to_category(val: float) -> int:
        cat = round(val)
        return max(min_rating, min(max_rating, cat)) - min_rating

    cat_a = [to_category(v) for v in rater_a]
    cat_b = [to_category(v) for v in rater_b]

    # Verify variability assumption
    unique_a = len(set(cat_a))
    unique_b = len(set(cat_b))
    if unique_a < 2 and unique_b < 2:
        return 1.0 if cat_a == cat_b else 0.0
    if unique_a < 2 or unique_b < 2:
        return 0.0

    # Confusion matrix O
    O = [[0.0] * num_categories for _ in range(num_categories)]
    for a, b in zip(cat_a, cat_b):
        O[a][b] += 1.0

    # Marginals
    hist_a = [sum(O[i][j] for j in range(num_categories)) for i in range(num_categories)]
    hist_b = [sum(O[i][j] for i in range(num_categories)) for j in range(num_categories)]

    # Expected matrix E
    E = [[(hist_a[i] * hist_b[j]) / n for j in range(num_categories)] for i in range(num_categories)]

    # Quadratic weight matrix W
    max_dist_sq = (num_categories - 1) ** 2
    W = [[1.0 - ((i - j) ** 2) / max_dist_sq for j in range(num_categories)] for i in range(num_categories)]

    # Compute observed & expected agreement
    Po = sum(W[i][j] * O[i][j] for i in range(num_categories) for j in range(num_categories)) / n
    Pe = sum(W[i][j] * E[i][j] for i in range(num_categories) for j in range(num_categories)) / n

    if abs(1.0 - Pe) < 1e-9:
        return 1.0 if abs(Po - Pe) < 1e-9 else 0.0

    kappa = (Po - Pe) / (1.0 - Pe)
    return round(float(kappa), 4)


def compute_mae(x: list[float], y: list[float]) -> float:
    """Compute Mean Absolute Error between two sets of ratings."""
    if not x or len(x) != len(y):
        return 0.0
    return round(sum(abs(a - b) for a, b in zip(x, y)) / len(x), 4)


HUMAN_ANNOTATIONS_PATH = Path(__file__).parent / "human_annotations.json"


def load_synthetic_calibration_fixtures() -> list[HumanLabeledSample]:
    """Load deterministic synthetic fixtures for CI / unit test validation."""
    fixtures: list[HumanLabeledSample] = []
    for item in SYNTHETIC_CALIBRATION_FIXTURES:
        normalized = _normalize_sample_scores(item)
        normalized["is_synthetic"] = True
        normalized["annotation_status"] = "SYNTHETIC_FIXTURE"
        fixtures.append(HumanLabeledSample.model_validate(normalized))
    return fixtures


def load_human_ground_truth_dataset(
    annotations_path: Path | None = None,
    verified_only: bool = True,
) -> list[HumanLabeledSample]:
    """Load empirical human ground truth dataset (from in-memory list and persisted JSON store)."""
    raw_candidates = [HumanLabeledSample.model_validate(_normalize_sample_scores(item)) for item in HUMAN_GROUND_TRUTH_DATASET]
    path = annotations_path or HUMAN_ANNOTATIONS_PATH
    if path.exists():
        raw_items = json.loads(path.read_text(encoding="utf-8"))
        for item in raw_items:
            raw_candidates.append(HumanLabeledSample.model_validate(_normalize_sample_scores(item)))

    samples: list[HumanLabeledSample] = []
    for parsed in raw_candidates:
        if parsed.is_synthetic or parsed.annotation_status != "COMPLETED":
            continue
        if not parsed.reference_script or not parsed.reference_script.strip():
            continue
        if verified_only and (parsed.human_evaluation is None or not parsed.human_evaluation.is_verified):
            continue
        samples.append(parsed)
    return samples


def _orm_to_human_labeled_sample(row: HumanCalibrationAnnotation) -> HumanLabeledSample:
    scores = dict(row.dimension_scores)
    scores["composite"] = row.composite_score
    human_eval = HumanEvaluationRecord(
        evaluator_id=row.evaluator_id,
        rubric_version=row.rubric_version,
        evaluated_at=row.evaluated_at,
        dimension_scores=row.dimension_scores,
        dimension_rationales=row.dimension_rationales,
        composite_score=row.composite_score,
        is_verified=row.is_verified,
        verifier_id=row.verifier_id,
        verified_at=row.verified_at,
        verification_notes=row.verification_notes,
    )
    return HumanLabeledSample.model_validate(
        _normalize_sample_scores({
            "sample_id": row.sample_id,
            "test_case_id": row.test_case_id,
            "title": row.title,
            "target_language": row.target_language,
            "genre": row.genre,
            "reference_script": row.reference_script,
            "is_synthetic": False,
            "annotation_status": "COMPLETED",
            "human_evaluation": human_eval.model_dump(),
            "human_scores": scores,
            "human_notes": row.human_notes,
        })
    )


async def load_human_ground_truth_from_db(
    db: AsyncSession,
    verified_only: bool = True,
) -> list[HumanLabeledSample]:
    """Load durable empirical human-labeled samples from PostgreSQL/SQLAlchemy."""
    stmt = select(HumanCalibrationAnnotation)
    if verified_only:
        stmt = stmt.where(HumanCalibrationAnnotation.is_verified.is_(True))
    rows = (await db.scalars(stmt)).all()
    results: list[HumanLabeledSample] = []
    for row in rows:
        if not row.reference_script or not row.reference_script.strip():
            continue
        results.append(_orm_to_human_labeled_sample(row))
    return results


async def save_human_annotation_db(
    db: AsyncSession,
    sample: HumanLabeledSample,
    submitted_by_user_id: str | None = None,
) -> HumanLabeledSample:
    """Persist a human-labeled annotation to the database (always starts unverified)."""
    if sample.is_synthetic or sample.annotation_status != "COMPLETED" or sample.human_evaluation is None:
        raise ValueError("Only completed non-synthetic human annotations can be saved.")
    if not sample.reference_script or not sample.reference_script.strip():
        raise ValueError("A valid non-empty reference_script is required for human calibration.")

    existing = await db.scalar(
        select(HumanCalibrationAnnotation).where(HumanCalibrationAnnotation.sample_id == sample.sample_id)
    )
    if existing:
        existing.test_case_id = sample.test_case_id
        existing.title = sample.title
        existing.target_language = sample.target_language
        existing.genre = sample.genre
        existing.reference_script = sample.reference_script
        existing.evaluator_id = sample.human_evaluation.evaluator_id
        existing.submitted_by_user_id = submitted_by_user_id
        existing.is_verified = False
        existing.verifier_id = None
        existing.verified_by_user_id = None
        existing.verified_at = None
        existing.verification_notes = ""
        existing.rubric_version = sample.human_evaluation.rubric_version
        existing.evaluated_at = sample.human_evaluation.evaluated_at
        existing.dimension_scores = sample.human_evaluation.dimension_scores
        existing.dimension_rationales = sample.human_evaluation.dimension_rationales
        existing.composite_score = sample.human_evaluation.composite_score
        existing.human_notes = sample.human_notes
        row = existing
    else:
        row = HumanCalibrationAnnotation(
            sample_id=sample.sample_id,
            test_case_id=sample.test_case_id,
            title=sample.title,
            target_language=sample.target_language,
            genre=sample.genre,
            reference_script=sample.reference_script,
            evaluator_id=sample.human_evaluation.evaluator_id,
            submitted_by_user_id=submitted_by_user_id,
            is_verified=False,
            rubric_version=sample.human_evaluation.rubric_version,
            evaluated_at=sample.human_evaluation.evaluated_at,
            dimension_scores=sample.human_evaluation.dimension_scores,
            dimension_rationales=sample.human_evaluation.dimension_rationales,
            composite_score=sample.human_evaluation.composite_score,
            human_notes=sample.human_notes,
        )
        db.add(row)

    await db.commit()
    await db.refresh(row)
    return _orm_to_human_labeled_sample(row)


async def verify_human_annotation_db(
    db: AsyncSession,
    sample_id: str,
    verifier_id: str,
    verified_by_user_id: str | None = None,
    verification_notes: str = "",
) -> HumanLabeledSample:
    """Independently verify a human annotation. Rejects self-verification by the original annotator."""
    row = await db.scalar(
        select(HumanCalibrationAnnotation).where(HumanCalibrationAnnotation.sample_id == sample_id)
    )
    if not row:
        raise KeyError(f"Human calibration annotation '{sample_id}' not found.")

    if row.evaluator_id.strip().lower() == verifier_id.strip().lower():
        raise PermissionError("Independent verification required: original annotator cannot verify their own annotation.")
    if row.submitted_by_user_id is not None and verified_by_user_id is not None and row.submitted_by_user_id == verified_by_user_id:
        raise PermissionError("Independent verification required: submitting user cannot verify their own annotation.")

    row.is_verified = True
    row.verifier_id = verifier_id
    row.verified_by_user_id = verified_by_user_id
    row.verified_at = datetime.now(timezone.utc).isoformat()
    row.verification_notes = verification_notes
    await db.commit()
    await db.refresh(row)
    return _orm_to_human_labeled_sample(row)


async def get_pending_annotation_queue_db(db: AsyncSession) -> list[dict[str, Any]]:
    """Return golden dataset test cases that do not yet have verified human annotations in DB."""
    from app.eval.golden_dataset import load_golden_dataset

    rows = (await db.scalars(select(HumanCalibrationAnnotation))).all()
    verified_ids = {r.sample_id for r in rows if r.is_verified}
    verified_case_ids = {r.test_case_id for r in rows if r.is_verified and r.test_case_id}

    pending: list[dict[str, Any]] = []
    for case in load_golden_dataset():
        if case.id not in verified_ids and case.id not in verified_case_ids:
            pending.append({
                "sample_id": case.id,
                "test_case_id": case.id,
                "title": case.title,
                "target_language": case.target_language,
                "genre": case.genre,
                "premise": case.premise,
                "annotation_status": "PENDING_HUMAN_ANNOTATION",
            })
    return pending


def save_human_annotation(
    sample: HumanLabeledSample,
    annotations_path: Path | None = None,
) -> HumanLabeledSample:
    """Persist a verified human-annotated calibration sample without fabricating synthetic data."""
    if sample.is_synthetic or sample.annotation_status != "COMPLETED" or sample.human_evaluation is None:
        raise ValueError("Only completed non-synthetic human annotations can be saved to ground truth.")

    path = annotations_path or HUMAN_ANNOTATIONS_PATH
    existing: list[dict[str, Any]] = []
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))

    # Upsert by sample_id
    filtered = [item for item in existing if item.get("sample_id") != sample.sample_id]
    filtered.append(sample.model_dump())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
    return sample


def get_pending_annotation_queue(annotations_path: Path | None = None) -> list[dict[str, Any]]:
    """Return golden dataset test cases that do not yet have completed human annotations."""
    from app.eval.golden_dataset import load_golden_dataset

    completed_ids = {s.sample_id for s in load_human_ground_truth_dataset(annotations_path)}
    completed_test_case_ids = {
        s.test_case_id for s in load_human_ground_truth_dataset(annotations_path) if s.test_case_id
    }
    pending: list[dict[str, Any]] = []
    for case in load_golden_dataset():
        if case.id not in completed_ids and case.id not in completed_test_case_ids:
            pending.append({
                "sample_id": case.id,
                "test_case_id": case.id,
                "title": case.title,
                "target_language": case.target_language,
                "genre": case.genre,
                "premise": case.premise,
                "annotation_status": "PENDING_HUMAN_ANNOTATION",
            })
    return pending


def load_calibration_dataset() -> list[HumanLabeledSample]:
    """Backward-compatible loader for synthetic test fixtures."""
    return load_synthetic_calibration_fixtures()

