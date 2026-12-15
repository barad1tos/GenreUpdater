"""Comprehensive unit tests for the scoring module."""

from unittest.mock import MagicMock

import pytest

from core.models.normalization import search_names
from core.models.track_models import ScoringConfig
from services.api.api_base import ScoredRelease
from services.api.year_score_resolver import YearScoreResolver
from services.api.year_scoring import (
    ArtistContext,
    ArtistPeriodContext,
    ReleaseScorer,
    create_release_scorer,
)
from tests.factories import release_record


def test_exact_single_beats_promo_with_a_partial_title() -> None:
    """An explicit catalog date cannot make a loose promo match the requested release."""
    weights = ReleaseScorer().scoring_config.model_copy(
        update={"source_mb_bonus": 25, "source_itunes_bonus": -10, "album_substring_penalty": -5},
    )
    scorer = ReleaseScorer(scoring_config=weights)
    scorer.current_year = 2026
    promo = release_record(
        artist="Zwyntar",
        title="Земля = Earth",
        year="2020",
        album_type="Single",
        releasegroup_first_date="2020-04-01",
        status="Promotion",
    )
    single = release_record(artist="Zwyntar", title="Земля - Single", year="2026", source="itunes")
    resolver = YearScoreResolver(
        console_logger=MagicMock(),
        current_year=2026,
        min_valid_year=1900,
        definitive_score_threshold=50,
        definitive_score_diff=15,
    )
    candidates = [
        ScoredRelease(**record, score=scorer.score_original_release(dict(record), "Zwyntar", "Земля", artist_context=ArtistContext()))
        for record in (promo, single)
    ]
    promo_without_date = {**promo, "releasegroup_first_date": None}
    assert candidates[0]["score"] == scorer.score_original_release(promo_without_date, "Zwyntar", "Земля", artist_context=ArtistContext())
    year, _, _ = resolver.select_best_year(resolver.aggregate_year_scores(candidates), candidates, existing_year="2020")

    assert year == "2026"


class TestArtistPeriodContext:
    """Test the ArtistPeriodContext TypedDict."""

    def test_initialization_with_dates(self) -> None:
        """Test creating context with activity dates."""
        context: ArtistPeriodContext = {"start_year": 1970, "end_year": 2020}

        assert context["start_year"] == 1970
        assert context["end_year"] == 2020

    def test_initialization_without_dates(self) -> None:
        """Test creating context without activity dates."""
        context: ArtistPeriodContext = {"start_year": None, "end_year": None}

        assert context["start_year"] is None
        assert context["end_year"] is None

    def test_partial_initialization(self) -> None:
        """Test creating context with partial data."""
        context: ArtistPeriodContext = {"start_year": 1980}

        assert context["start_year"] == 1980
        assert context.get("end_year") is None

    def test_empty_context(self) -> None:
        """Test creating empty context."""
        context: ArtistPeriodContext = {}

        assert context.get("start_year") is None
        assert context.get("end_year") is None


class TestScoringConfig:
    """Test the ScoringConfig Pydantic BaseModel."""

    def test_default_configuration(self) -> None:
        """Test default scoring configuration from ReleaseScorer."""
        scorer = ReleaseScorer()
        cfg = scorer.scoring_config

        # Check base scoring values
        assert cfg.base_score == 10
        assert cfg.artist_exact_match_bonus == 20
        assert cfg.album_exact_match_bonus == 25
        assert cfg.album_variation_bonus == 10

        # Check penalties
        assert cfg.album_substring_penalty == -15
        assert cfg.status_bootleg_penalty == -50

        # Check source bonuses
        assert cfg.source_mb_bonus == 5
        assert cfg.source_discogs_bonus == 2
        assert cfg.source_itunes_bonus == 4

    def test_custom_configuration(self) -> None:
        """Test custom scoring configuration."""
        scorer = ReleaseScorer()
        # Override specific fields via a new ScoringConfig with custom values
        custom = scorer.scoring_config.model_copy(
            update={
                "base_score": 20,
                "artist_exact_match_bonus": 30,
                "album_exact_match_bonus": 35,
                "source_mb_bonus": 10,
            },
        )
        scorer = ReleaseScorer(scoring_config=custom)

        assert scorer.scoring_config.base_score == 20
        assert scorer.scoring_config.artist_exact_match_bonus == 30
        assert scorer.scoring_config.album_exact_match_bonus == 35
        assert scorer.scoring_config.source_mb_bonus == 10

    def test_scoring_config_structure(self) -> None:
        """Test that ScoringConfig Pydantic model validates correctly."""
        scorer = ReleaseScorer()
        cfg = scorer.scoring_config

        assert isinstance(cfg, ScoringConfig)
        assert cfg.base_score == 10
        assert cfg.artist_exact_match_bonus == 20
        # All penalty fields must be <= 0
        assert cfg.album_substring_penalty <= 0
        assert cfg.artist_mismatch_penalty <= 0
        assert cfg.future_year_penalty <= 0


class TestReleaseScorer:
    """Test the ReleaseScorer class."""

    @pytest.fixture
    def mock_logger(self) -> MagicMock:
        """Create a mock logger."""
        return MagicMock()

    @pytest.fixture
    def custom_config(self) -> ScoringConfig:
        """Create custom scoring configuration."""
        scorer = ReleaseScorer()
        return scorer.scoring_config.model_copy(
            update={"base_score": 15, "artist_exact_match_bonus": 25, "album_exact_match_bonus": 30},
        )

    @pytest.fixture
    def scorer(self, mock_logger: MagicMock) -> ReleaseScorer:
        """Create a scorer instance."""
        return ReleaseScorer(console_logger=mock_logger)

    @pytest.fixture
    def sample_release(self) -> dict:
        """Create a sample release for testing."""
        return {
            "id": "123",
            "title": "Test Album",
            "artist": "Test Artist",
            "year": "2020",
            "country": "US",
            "album_type": "album",
            "status": "official",
            "source": "musicbrainz",
        }

    def test_score_original_release_complete(self, scorer: ReleaseScorer, sample_release: dict) -> None:
        """Test scoring with complete metadata."""
        score = scorer.score_original_release(
            sample_release, "test artist", "test album", artist_context=ArtistContext(region="us"), source="musicbrainz"
        )
        assert score > 30  # Should get base score plus bonuses

    def test_score_original_release_partial(self, scorer: ReleaseScorer) -> None:
        """Test scoring with partial metadata."""
        release = {"title": "Test Album", "artist": "Test Artist", "year": "2020", "source": "musicbrainz"}
        score = scorer.score_original_release(release, "test artist", "test album", artist_context=ArtistContext(), source="musicbrainz")
        assert score > 0  # Should still get some score

    @pytest.mark.parametrize(
        ("title", "artist", "album"),
        [
            ("Solarikolo", "morj", "Пластилиновая Балерина"),  # another single by the artist
            ("Drop Dead Years", "Bill Burr", "Walk Your Way Out"),  # the artist's other album, from a lookup fallback
        ],
    )
    def test_a_release_with_an_unrelated_title_cannot_date_the_album(self, scorer: ReleaseScorer, title: str, artist: str, album: str) -> None:
        """Another release by the artist says nothing about this album's year, however well the rest matches."""
        release = {"title": title, "artist": artist, "year": "2015", "album_type": "Album", "status": "Official", "source": "musicbrainz"}

        score = scorer.score_original_release(release, artist.lower(), album.lower(), artist_context=ArtistContext(), source="musicbrainz")

        assert score == 0

    @pytest.mark.parametrize(
        ("title", "album"),
        [
            ("Battles", "Battles"),
            ("Battles (Deluxe)", "Battles"),
            ("Battles", "Battles (Deluxe Edition)"),
            ("Battles Live", "Battles"),  # substring: penalized, still a candidate
            ("III:Trauma", search_names("Dry the River", "III:Trauma")[1]),  # the search rewrites ":" to a space
            ("Fire&Water", search_names("Free", "Fire&Water")[1]),  # and "&" to "and"
            ("Split w/ Band", search_names("A", "Split w/ Band")[1]),  # and "w/" to "with"
            ("Split W/ Band", search_names("A", "Split w/ Band")[1]),  # whatever the case
            ("Café Bleu", "Cafe Bleu"),  # accents
            ("Déjà Vu", "deja vu"),
            ("Robot Hive / Exodus", "Exodus"),  # a split release dates its second side too
        ],
    )
    def test_related_titles_stay_candidates(self, scorer: ReleaseScorer, title: str, album: str) -> None:
        release = {"title": title, "artist": "In Flames", "year": "2016", "album_type": "Album", "status": "Official", "source": "musicbrainz"}

        assert scorer.score_original_release(release, "in flames", album.lower(), artist_context=ArtistContext(), source="musicbrainz") > 0

    @pytest.mark.parametrize(
        ("title", "album"),
        [
            ("", "Battles"),  # a release without a title tells nothing about any album
            ("Plastilinovaya Balerina", "Пластилиновая Балерина"),  # transliterated: left to verification, not guessed
        ],
    )
    def test_titles_that_cannot_be_matched_drop_the_release(self, scorer: ReleaseScorer, title: str, album: str) -> None:
        release = {"title": title, "artist": "A", "year": "2016", "album_type": "Album", "status": "Official", "source": "musicbrainz"}

        assert scorer.score_original_release(release, "a", album.lower(), artist_context=ArtistContext(), source="musicbrainz") == 0

    def test_score_invalid_year(self, scorer: ReleaseScorer) -> None:
        """Test scoring with invalid year."""
        release = {"title": "Album", "artist": "Artist", "year": "invalid", "source": "test"}
        score = scorer.score_original_release(release, "artist", "album", artist_context=ArtistContext(), source="test")
        assert score == 0  # Invalid year should score zero

    def test_score_source_quality(self, scorer: ReleaseScorer) -> None:
        """Test source quality scoring."""
        # MusicBrainz should score higher than others
        mb_release = {"title": "Album", "artist": "Artist", "year": "2020", "source": "musicbrainz"}
        mb_score = scorer.score_original_release(mb_release, "artist", "album", artist_context=ArtistContext(), source="musicbrainz")

        # Discogs should score well but less than MB
        discogs_release = {"title": "Album", "artist": "Artist", "year": "2020", "source": "discogs"}
        discogs_score = scorer.score_original_release(discogs_release, "artist", "album", artist_context=ArtistContext(), source="discogs")

        # Unknown source should score lower
        unknown_release = {"title": "Album", "artist": "Artist", "year": "2020", "source": "unknown"}
        unknown_score = scorer.score_original_release(unknown_release, "artist", "album", artist_context=ArtistContext())

        # MusicBrainz gets a bonus, so should score higher
        assert mb_score >= discogs_score
        assert discogs_score >= unknown_score

    def test_year_validation(self, scorer: ReleaseScorer) -> None:
        """Test year validation in scoring."""
        # Valid year should score
        valid_release = {"title": "Album", "artist": "Artist", "year": "2020", "source": "test"}
        valid_score = scorer.score_original_release(valid_release, "artist", "album", artist_context=ArtistContext())
        assert valid_score > 0

        self._assert_invalid_year_scores_zero("20", scorer)
        self._assert_invalid_year_scores_zero("", scorer)

    @staticmethod
    def _assert_invalid_year_scores_zero(
        year_value: str,
        scorer: ReleaseScorer,
    ) -> None:
        """Assert that invalid year format scores zero."""
        invalid_release = {
            "title": "Album",
            "artist": "Artist",
            "year": year_value,
            "source": "test",
        }
        invalid_score = scorer.score_original_release(invalid_release, "artist", "album", artist_context=ArtistContext())
        assert invalid_score == 0

    def test_artist_period_context(self, scorer: ReleaseScorer) -> None:
        """Test scoring with artist period context."""
        context: ArtistPeriodContext = {"start_year": 1980, "end_year": 2000}

        # Release within period should score better
        within_release = {"title": "Album", "artist": "Artist", "year": "1990", "source": "test"}
        within_score = scorer.score_original_release(within_release, "artist", "album", artist_context=ArtistContext(period=context))

        # Release outside period should be penalized
        outside_release = {"title": "Album", "artist": "Artist", "year": "2010", "source": "test"}
        outside_score = scorer.score_original_release(outside_release, "artist", "album", artist_context=ArtistContext(period=context))

        # Within period should score higher
        assert within_score > outside_score

    def test_country_matching(self, scorer: ReleaseScorer) -> None:
        """Test country/region matching in scoring."""
        # Matching country should get bonus
        matching_release = {"title": "Album", "artist": "Artist", "year": "2020", "country": "US", "source": "test"}
        matching_score = scorer.score_original_release(matching_release, "artist", "album", artist_context=ArtistContext(region="us"))

        # Different country should not get bonus
        different_release = {"title": "Album", "artist": "Artist", "year": "2020", "country": "JP", "source": "test"}
        different_score = scorer.score_original_release(different_release, "artist", "album", artist_context=ArtistContext(region="us"))

        # Matching should score higher
        assert matching_score > different_score

    def test_release_type_scoring(self, scorer: ReleaseScorer) -> None:
        """Test release type scoring."""
        # Album should get bonus
        album_release = {"title": "Album", "artist": "Artist", "year": "2020", "album_type": "album", "source": "test"}
        album_score = scorer.score_original_release(album_release, "artist", "album", artist_context=ArtistContext())

        # Compilation should get penalty
        compilation_release = {"title": "Album", "artist": "Artist", "year": "2020", "album_type": "compilation", "source": "test"}
        compilation_score = scorer.score_original_release(compilation_release, "artist", "album", artist_context=ArtistContext())

        # Album should score higher than compilation
        assert album_score > compilation_score

    def test_score_release_complete(self, scorer: ReleaseScorer, sample_release: dict) -> None:
        """Test complete release scoring with all features."""
        context: ArtistPeriodContext = {"start_year": 2015, "end_year": 2023}

        score = scorer.score_original_release(sample_release, "test artist", "test album", artist_context=ArtistContext(region="us", period=context))

        assert isinstance(score, int)
        assert score >= 0

    def test_score_release_without_context(self, scorer: ReleaseScorer, sample_release: dict) -> None:
        """Test scoring without artist context."""
        score = scorer.score_original_release(sample_release, "test artist", "test album", artist_context=ArtistContext())

        assert isinstance(score, int)
        assert score >= 0

    def test_perfect_match_bonus(self, scorer: ReleaseScorer) -> None:
        """Test perfect artist and album match bonus."""
        release = {"title": "Test Album", "artist": "Test Artist", "year": "2020", "source": "musicbrainz"}

        # Perfect match should score higher
        perfect_score = scorer.score_original_release(
            release,
            "test artist",  # Exact match (normalized)
            "test album",  # Exact match (normalized)
            artist_context=ArtistContext(),
        )

        # Mismatch should score lower
        mismatch_score = scorer.score_original_release(release, "different artist", "different album", artist_context=ArtistContext())

        assert perfect_score > mismatch_score


class TestCreateFunction:
    """Test the create_release_scorer factory function."""

    def test_create_scorer(self) -> None:
        """Test creating a scorer instance."""
        mock_logger = MagicMock()
        base_scorer = ReleaseScorer()
        custom_config = base_scorer.scoring_config.model_copy(
            update={"base_score": 20, "artist_exact_match_bonus": 30},
        )

        scorer = create_release_scorer(scoring_config=custom_config, min_valid_year=1950, definitive_score_threshold=90, console_logger=mock_logger)

        assert isinstance(scorer, ReleaseScorer)
        assert scorer.scoring_config.base_score == 20
        assert scorer.min_valid_year == 1950
        assert scorer.definitive_score_threshold == 90
        assert scorer.console_logger == mock_logger


class TestCrossScriptMatching:
    """Test cross-script artist matching for iTunes/Apple Music results.

    iTunes returns Latinized artist names for non-Latin artists (e.g., Cyrillic),
    but preserves original script for album titles. This tests that cross-script
    comparisons (Cyrillic target vs Latin result) don't get heavily penalized.
    """

    @pytest.fixture
    def scorer(self) -> ReleaseScorer:
        """Create a scorer instance for testing."""
        return create_release_scorer()

    def test_cross_script_cyrillic_vs_latin_gets_reduced_penalty(self, scorer: ReleaseScorer) -> None:
        """Test Cyrillic vs Latin artist comparison gets reduced penalty.

        iTunes returns 'Druha Rika' for 'Друга Ріка' but album titles in Cyrillic.
        This should not be penalized as heavily as unrelated artists.
        """
        # iTunes result: Latin artist, Cyrillic album (matches)
        itunes_release = {
            "title": "Два",  # Cyrillic album (exact match)
            "artist": "Druha Rika",  # Latin (transliterated)
            "year": "2003",
            "album_type": "Album",
            "source": "itunes",
        }

        # Target: Cyrillic artist, Cyrillic album
        cross_script_score = scorer.score_original_release(
            itunes_release,
            artist_norm="друга ріка",  # Cyrillic target
            album_norm="два",  # Matches
            artist_context=ArtistContext(),
        )

        # Score should be positive (not filtered out)
        assert cross_script_score > 0, "Cross-script match should have positive score"

    def test_cross_script_detection_method(self, scorer: ReleaseScorer) -> None:
        """Test the _is_cross_script_comparison method directly."""
        # Cyrillic vs Latin should be cross-script
        assert scorer._is_cross_script_comparison("друга ріка", "druha rika") is True

        # Same script (both Latin) should not be cross-script
        assert scorer._is_cross_script_comparison("pink floyd", "the beatles") is False

        # Same script (both Cyrillic) should not be cross-script
        assert scorer._is_cross_script_comparison("друга ріка", "океан ельзи") is False

    def test_cross_script_vs_same_script_mismatch(self, scorer: ReleaseScorer) -> None:
        """Test cross-script gets smaller penalty than same-script mismatch.

        Cross-script (Cyrillic vs Latin) should be penalized less because
        it's likely a transliteration, not a completely wrong artist.
        """
        release = {"title": "Album", "artist": "Artist", "year": "2020", "source": "test"}

        # Same-script mismatch (both Latin, unrelated)
        same_script_score = scorer.score_original_release(
            release,
            artist_norm="completely different",  # Latin, unrelated
            album_norm="album",
            artist_context=ArtistContext(),
        )

        # Cross-script (Cyrillic target, Latin result)
        release_latin = {"title": "Album", "artist": "Druha Rika", "year": "2020", "source": "test"}
        cross_script_score = scorer.score_original_release(
            release_latin,
            artist_norm="друга ріка",  # Cyrillic target
            album_norm="album",
            artist_context=ArtistContext(),
        )

        # Cross-script should score higher (smaller penalty)
        assert cross_script_score > same_script_score, (
            f"Cross-script ({cross_script_score}) should score higher than same-script mismatch ({same_script_score})"
        )

    def test_japanese_vs_latin_is_cross_script(self, scorer: ReleaseScorer) -> None:
        """Test Japanese vs Latin is detected as cross-script."""
        assert scorer._is_cross_script_comparison("音楽", "ongaku") is True

    def test_arabic_vs_latin_is_cross_script(self, scorer: ReleaseScorer) -> None:
        """Test Arabic vs Latin is detected as cross-script."""
        assert scorer._is_cross_script_comparison("موسيقى", "musica") is True


class TestSoundtrackCompensation:
    """Test soundtrack compensation for exact album matches.

    When target artist is "Various Artists", "OST", etc., APIs return the actual
    composer (e.g., "Hans Zimmer" for Interstellar). This tests that exact album
    matches with confirmed soundtrack genre get compensated properly.
    """

    @pytest.fixture
    def scorer(self) -> ReleaseScorer:
        """Create a scorer instance for testing."""
        return create_release_scorer()

    def test_soundtrack_compensation_all_conditions_met(self, scorer: ReleaseScorer) -> None:
        """Test compensation when all conditions are met.

        1. Target artist is "Various Artists" (soundtrack pattern)
        2. Album matches EXACTLY
        3. Genre confirms "Soundtrack"
        """
        release = {
            "title": "Interstellar",
            "artist": "Hans Zimmer",
            "year": "2014",
            "genre": "Soundtrack",
            "album_type": "Album",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="interstellar",
            artist_context=ArtistContext(),
        )

        # Score should be positive (compensation offsets artist mismatch)
        assert score > 30, f"Soundtrack with exact match should score well, got {score}"

    def test_soundtrack_no_compensation_without_exact_album_match(self, scorer: ReleaseScorer) -> None:
        """Test no compensation when album doesn't match exactly."""
        release = {
            "title": "Interstellar (Original Motion Picture Soundtrack)",
            "artist": "Hans Zimmer",
            "year": "2014",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="interstellar",  # Not exact match
            artist_context=ArtistContext(),
        )

        # May still score positive due to album variation bonus,
        # but should be lower than exact match
        exact_release = {
            "title": "Interstellar",
            "artist": "Hans Zimmer",
            "year": "2014",
            "genre": "Soundtrack",
            "source": "itunes",
        }
        exact_score = scorer.score_original_release(
            exact_release,
            artist_norm="various artists",
            album_norm="interstellar",
            artist_context=ArtistContext(),
        )

        assert exact_score > score, "Exact match should score higher than variation"

    def test_soundtrack_no_compensation_without_genre(self, scorer: ReleaseScorer) -> None:
        """Test no compensation when genre doesn't confirm soundtrack."""
        release = {
            "title": "Interstellar",
            "artist": "Hans Zimmer",
            "year": "2014",
            "genre": "Electronic",  # Not soundtrack!
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="interstellar",
            artist_context=ArtistContext(),
        )

        # Without genre confirmation, no compensation
        # Score should be much lower due to artist mismatch
        assert score < 30, f"Without soundtrack genre, score should be low, got {score}"

    def test_soundtrack_no_compensation_for_regular_artist(self, scorer: ReleaseScorer) -> None:
        """Test no compensation when target artist isn't a soundtrack pattern."""
        release = {
            "title": "Album Name",
            "artist": "Different Artist",
            "year": "2020",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="pink floyd",  # Regular artist, not soundtrack pattern
            album_norm="album name",
            artist_context=ArtistContext(),
        )

        # Regular artist mismatch should get full penalty
        assert score < 20, f"Regular artist mismatch should score low, got {score}"

    def test_is_soundtrack_artist_patterns(self, scorer: ReleaseScorer) -> None:
        """Test _is_soundtrack_artist detects various patterns."""
        # Positive cases
        assert scorer._is_soundtrack_artist("various artists") is True
        assert scorer._is_soundtrack_artist("Various Artists") is True
        assert scorer._is_soundtrack_artist("OST") is True
        assert scorer._is_soundtrack_artist("ost") is True
        assert scorer._is_soundtrack_artist("original soundtrack") is True
        assert scorer._is_soundtrack_artist("Original Motion Picture Soundtrack") is True
        assert scorer._is_soundtrack_artist("Soundtrack") is True
        assert scorer._is_soundtrack_artist("film soundtrack") is True
        assert scorer._is_soundtrack_artist("game soundtrack") is True
        assert scorer._is_soundtrack_artist("VA") is True

        # Negative cases
        assert scorer._is_soundtrack_artist("Hans Zimmer") is False
        assert scorer._is_soundtrack_artist("Pink Floyd") is False
        assert scorer._is_soundtrack_artist("The Beatles") is False
        assert scorer._is_soundtrack_artist("") is False

    def test_soundtrack_genre_variations(self, scorer: ReleaseScorer) -> None:
        """Test various soundtrack genre strings are recognized."""
        base_release = {
            "title": "Test Album",
            "artist": "Hans Zimmer",
            "year": "2020",
            "source": "itunes",
        }

        # Test various genre variations
        for genre in ["Soundtrack", "soundtrack", "Film Score", "film score", "OST", "ost"]:
            release = {**base_release, "genre": genre}
            score = scorer.score_original_release(
                release,
                artist_norm="various artists",
                album_norm="test album",
                artist_context=ArtistContext(),
            )
            assert score > 20, f"Genre '{genre}' should trigger compensation, got {score}"

    def test_interstellar_example(self, scorer: ReleaseScorer) -> None:
        """Test the Interstellar example from the original issue.

        User has: "Various Artists - Interstellar"
        iTunes returns: "Hans Zimmer - Interstellar (Original Motion Picture Soundtrack)"

        With edition stripping and exact match + genre, this should score well.
        """
        release = {
            "title": "Interstellar (Original Motion Picture Soundtrack)",
            "artist": "Hans Zimmer",
            "year": "2014",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        # Note: album_orig is used for edition stripping
        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="interstellar",  # Normalized target
            artist_context=ArtistContext(),
            album_orig="Interstellar (Original Motion Picture Soundtrack)",  # For stripping
        )

        # With edition stripping, titles should match
        # Album variation bonus should apply even without full compensation
        assert score > 0, f"Interstellar soundtrack should score positively, got {score}"

    def test_soundtrack_substring_match_with_dash_suffix(self, scorer: ReleaseScorer) -> None:
        """Test 'Aladdin' matches 'Aladdin - Original Soundtrack'.

        Soundtrack suffixes without parentheses should still match via substring.
        """
        release = {
            "title": "Aladdin - Original Soundtrack",
            "artist": "Alan Menken",
            "year": "1992",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="aladdin",
            artist_context=ArtistContext(),
        )

        # Substring match + genre confirmation should trigger compensation
        # Score is positive (compensates for artist mismatch + album substring penalties)
        assert score > 0, f"Aladdin soundtrack should have positive score with substring match, got {score}"

    def test_soundtrack_substring_match_api_has_longer_title(self, scorer: ReleaseScorer) -> None:
        """Test target contained in API result (longer API title)."""
        release = {
            "title": "Dune Part Two Original Motion Picture Soundtrack",
            "artist": "Hans Zimmer",
            "year": "2024",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="ost",
            album_norm="dune part two",
            artist_context=ArtistContext(),
        )

        # Score is positive (compensates for artist mismatch + album substring penalties)
        assert score > 0, f"Dune soundtrack should have positive score via substring, got {score}"

    def test_soundtrack_no_substring_match_unrelated_albums(self, scorer: ReleaseScorer) -> None:
        """Test unrelated albums don't get compensation even with soundtrack genre."""
        release = {
            "title": "Disney Hits Collection",
            "artist": "Various Artists",
            "year": "2020",
            "genre": "Soundtrack",
            "source": "itunes",
        }

        score = scorer.score_original_release(
            release,
            artist_norm="various artists",
            album_norm="aladdin",  # Not in "Disney Hits Collection"
            artist_context=ArtistContext(),
        )

        # No substring match → no compensation
        assert score < 30, f"Unrelated album should not get compensation, got {score}"


class TestScoringBranchCoverage:
    """Tests for uncovered scoring branches."""

    @pytest.fixture
    def scorer(self) -> ReleaseScorer:
        """Create a scorer with a mock logger."""
        return ReleaseScorer(console_logger=MagicMock())

    def test_ep_single_type_penalty(self, scorer: ReleaseScorer) -> None:
        """EP/single releases should receive a penalty."""
        ep = {"title": "Single", "artist": "A", "year": "2020", "album_type": "single", "source": "test"}
        album = {"title": "Album", "artist": "A", "year": "2020", "album_type": "album", "source": "test"}
        assert scorer.score_original_release(album, "a", "album", artist_context=ArtistContext()) > scorer.score_original_release(
            ep, "a", "single", artist_context=ArtistContext()
        )

    def test_bootleg_status_penalty(self, scorer: ReleaseScorer) -> None:
        """Bootleg status should score lower than official."""
        official = {"title": "X", "artist": "A", "year": "2020", "status": "official", "source": "test"}
        bootleg = {"title": "X", "artist": "A", "year": "2020", "status": "bootleg", "source": "test"}
        assert scorer.score_original_release(official, "a", "x", artist_context=ArtistContext()) > scorer.score_original_release(
            bootleg, "a", "x", artist_context=ArtistContext()
        )

    def test_promo_status_penalty(self, scorer: ReleaseScorer) -> None:
        """Promo status should score lower than official."""
        official = {"title": "X", "artist": "A", "year": "2020", "status": "official", "source": "test"}
        promo = {"title": "X", "artist": "A", "year": "2020", "status": "promotional", "source": "test"}
        assert scorer.score_original_release(official, "a", "x", artist_context=ArtistContext()) > scorer.score_original_release(
            promo, "a", "x", artist_context=ArtistContext()
        )

    @pytest.mark.parametrize("source", ["musicbrainz", "discogs", "itunes"])
    def test_reissue_keywords_in_the_title_are_penalized_for_every_source(self, source: str) -> None:
        """The configured reissue keywords mark a reissue whichever provider the release came from."""
        release = {"title": "Animals (2018 Remastered)", "artist": "Pink Floyd", "year": "2018", "source": source}
        plain = ReleaseScorer(remaster_keywords=["Remastered"]).score_original_release(
            release, "pink floyd", "animals", artist_context=ArtistContext(), source=source
        )
        keyed = ReleaseScorer(remaster_keywords=["Remastered"], reissue_keywords=["Remaster"]).score_original_release(
            release, "pink floyd", "animals", artist_context=ArtistContext(), source=source
        )

        assert keyed - plain == ReleaseScorer().scoring_config.reissue_penalty

    def test_an_empty_reissue_keyword_marks_nothing(self) -> None:
        """An empty entry in the keyword list would match every title, so it is ignored."""
        assert ReleaseScorer(reissue_keywords=["", "  ", "Remaster"]).reissue_keywords == ["remaster"]

    def test_rg_first_date_match_bonus(self, scorer: ReleaseScorer) -> None:
        """MusicBrainz release matching RG first date should get a bonus."""
        release_with_rg = {
            "title": "X",
            "artist": "A",
            "year": "2015",
            "source": "musicbrainz",
            "releasegroup_first_date": "2015-03-01",
        }
        release_without_rg = {
            "title": "X",
            "artist": "A",
            "year": "2015",
            "source": "musicbrainz",
        }
        score_with = scorer.score_original_release(release_with_rg, "a", "x", artist_context=ArtistContext(), source="musicbrainz")
        score_without = scorer.score_original_release(release_without_rg, "a", "x", artist_context=ArtistContext(), source="musicbrainz")
        assert score_with > score_without

    def test_year_before_artist_start_penalty(self, scorer: ReleaseScorer) -> None:
        """Year before artist start should be penalized."""
        period: ArtistPeriodContext = {"start_year": 2000, "end_year": 2020}
        early = {"title": "X", "artist": "A", "year": "1990", "source": "test"}
        within = {"title": "X", "artist": "A", "year": "2010", "source": "test"}
        assert scorer.score_original_release(within, "a", "x", artist_context=ArtistContext(period=period)) > scorer.score_original_release(
            early, "a", "x", artist_context=ArtistContext(period=period)
        )

    def test_year_near_artist_start_bonus(self, scorer: ReleaseScorer) -> None:
        """Year near artist start (0-1 years) should get a bonus."""
        period: ArtistPeriodContext = {"start_year": 2000, "end_year": 2020}
        near_start = {"title": "X", "artist": "A", "year": "2000", "source": "test"}
        mid_career = {"title": "X", "artist": "A", "year": "2010", "source": "test"}
        score_near = scorer.score_original_release(near_start, "a", "x", artist_context=ArtistContext(period=period))
        score_mid = scorer.score_original_release(mid_career, "a", "x", artist_context=ArtistContext(period=period))
        assert score_near > score_mid

    def test_year_after_artist_end_penalty(self, scorer: ReleaseScorer) -> None:
        """Year well after artist end should be penalized."""
        period: ArtistPeriodContext = {"start_year": 1980, "end_year": 2000}
        after = {"title": "X", "artist": "A", "year": "2020", "source": "test"}
        within = {"title": "X", "artist": "A", "year": "1995", "source": "test"}
        assert scorer.score_original_release(within, "a", "x", artist_context=ArtistContext(period=period)) > scorer.score_original_release(
            after, "a", "x", artist_context=ArtistContext(period=period)
        )

    def test_artist_period_comes_from_each_call(self, scorer: ReleaseScorer) -> None:
        """One scorer scores each call with the period passed to it, whatever period the previous call carried."""
        release = {"title": "X", "artist": "A", "year": "2000", "source": "test"}
        starts_that_year = ArtistContext(period={"start_year": 2000, "end_year": 2020})
        starts_later = ArtistContext(period={"start_year": 2010, "end_year": 2020})

        no_period_score = scorer.score_original_release(release, "a", "x", artist_context=ArtistContext())
        near_start_score = scorer.score_original_release(release, "a", "x", artist_context=starts_that_year)
        before_start_score = scorer.score_original_release(release, "a", "x", artist_context=starts_later)
        near_start_again = scorer.score_original_release(release, "a", "x", artist_context=starts_that_year)

        assert near_start_score - no_period_score == scorer.scoring_config.year_near_start_bonus
        assert before_start_score - no_period_score == scorer.scoring_config.year_before_start_penalty
        assert near_start_again == near_start_score

    def test_year_diff_from_rg_first_year(self, scorer: ReleaseScorer) -> None:
        """Release year far from RG first year should be penalized."""
        close = {
            "title": "X",
            "artist": "A",
            "year": "2015",
            "source": "musicbrainz",
            "releasegroup_first_date": "2015-01-01",
        }
        far = {
            "title": "X",
            "artist": "A",
            "year": "2025",
            "source": "musicbrainz",
            "releasegroup_first_date": "2015-01-01",
        }
        score_close = scorer.score_original_release(close, "a", "x", artist_context=ArtistContext(), source="musicbrainz")
        score_far = scorer.score_original_release(far, "a", "x", artist_context=ArtistContext(), source="musicbrainz")
        assert score_close > score_far

    def test_future_year_penalty(self, scorer: ReleaseScorer) -> None:
        """Future year releases should be penalized."""
        current = {"title": "X", "artist": "A", "year": "2020", "source": "test"}
        future = {"title": "X", "artist": "A", "year": "2099", "source": "test"}
        assert scorer.score_original_release(current, "a", "x", artist_context=ArtistContext()) > scorer.score_original_release(
            future, "a", "x", artist_context=ArtistContext()
        )

    def test_current_year_penalty(self, scorer: ReleaseScorer) -> None:
        """Current year releases should get a penalty when configured."""
        # Default current_year_penalty is 0; override to test the branch
        scorer.scoring_config = scorer.scoring_config.model_copy(update={"current_year_penalty": -10})
        current_yr = str(scorer.current_year)
        past_yr = str(scorer.current_year - 5)
        current = {"title": "X", "artist": "A", "year": current_yr, "source": "test"}
        past = {"title": "X", "artist": "A", "year": past_yr, "source": "test"}
        assert scorer.score_original_release(past, "a", "x", artist_context=ArtistContext()) > scorer.score_original_release(
            current, "a", "x", artist_context=ArtistContext()
        )

    def test_extract_rg_first_year_invalid(self, scorer: ReleaseScorer) -> None:
        """Invalid RG first date should not crash, returns None via suppress."""
        release = {
            "title": "X",
            "artist": "A",
            "year": "2020",
            "source": "musicbrainz",
            "releasegroup_first_date": "not-a-date",
        }
        # Should not crash; invalid RG date is silently ignored
        score = scorer.score_original_release(release, "a", "x", artist_context=ArtistContext(), source="musicbrainz")
        assert isinstance(score, int)


class TestExtractRgFirstYearDebugLog:
    """Cover the except (IndexError, ValueError, TypeError) branch in _extract_rg_first_year."""

    def test_logs_type_error_and_scores_without_first_date(self) -> None:
        """A failing date split is logged and leaves the release score without a group date."""
        mock_logger = MagicMock()
        scorer = ReleaseScorer(console_logger=mock_logger)
        release = dict(release_record())
        context = ArtistContext()
        date_without_split = MagicMock(spec=str)
        date_without_split.__len__.return_value = len("2020-01-01")
        date_without_split.split.side_effect = TypeError("simulated split failure")
        score_without_date = scorer.score_original_release(release, "Artist", "Album", artist_context=context)

        score = scorer.score_original_release({**release, "releasegroup_first_date": date_without_split}, "Artist", "Album", artist_context=context)

        assert score == score_without_date
        date_without_split.split.assert_called_once_with("-", maxsplit=1)
        assert any("Failed to extract RG first year" in call.args[0] for call in mock_logger.debug.call_args_list)


class TestCountryScore:
    """The major-market bonus belongs to the release's country, whatever is known about the artist."""

    @pytest.mark.parametrize("artist_region", [None, "", "SE"])
    def test_major_market_bonus_without_matching_region(self, artist_region: str | None) -> None:
        """A US release earns the major-market bonus when the artist's region is unknown or elsewhere."""
        scorer = ReleaseScorer()
        components: list[str] = []

        bonus = scorer._calculate_country_score({"country": "US"}, artist_region, components)

        assert bonus == scorer.scoring_config.country_major_market_bonus
        assert components == ["Country Major Market (US): +5"]

    def test_artist_region_match_outranks_major_market(self) -> None:
        """A release from the artist's own country earns the artist-region bonus instead."""
        scorer = ReleaseScorer()

        assert scorer._calculate_country_score({"country": "GB"}, "UK", []) == scorer.scoring_config.country_artist_match_bonus

    def test_release_without_country_scores_nothing(self) -> None:
        """No release country, no country bonus."""
        assert ReleaseScorer()._calculate_country_score({"country": None}, "US", []) == 0
