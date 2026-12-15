"""Quote docs/policy.md from tests: `says("R-01", "...")` fails if the section no longer says it."""

from functools import lru_cache

from returnguard.policy import document


@lru_cache(maxsize=1)
def _sections() -> dict[str, str]:
    return {s.id: " ".join(s.text.split()) for s in document.sections()}


def says(section_id: str, phrase: str) -> None:
    text = _sections().get(section_id)
    assert text is not None, f"{section_id} is gone from docs/policy.md"
    assert " ".join(phrase.split()) in text, (
        f"{section_id} no longer says {phrase!r}. Check the test below still matches the new wording.")
