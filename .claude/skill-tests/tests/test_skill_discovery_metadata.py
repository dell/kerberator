"""Validate discoverable metadata for every Kerberator skill."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

try:
    import yaml
except ImportError as exc:
    raise ImportError(
        "Skill metadata tests require PyYAML; install it with "
        "`python3 -m pip install PyYAML`."
    ) from exc


SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"
COLON_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "skill_metadata"
    / "unquoted_description_colon.md"
)


class SkillMetadataError(ValueError):
    """Invalid or undiscoverable SKILL.md metadata."""


def parse_frontmatter(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SkillMetadataError(f"{path}: cannot read skill metadata: {exc}") from exc
    if not lines or lines[0].strip() != "---":
        raise SkillMetadataError(f"{path}: missing YAML frontmatter opening delimiter")

    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as exc:
        raise SkillMetadataError(f"{path}: missing YAML frontmatter closing delimiter") from exc

    try:
        metadata = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise SkillMetadataError(f"{path}: invalid YAML frontmatter: {exc}") from exc
    if not isinstance(metadata, dict):
        raise SkillMetadataError(f"{path}: YAML frontmatter must be a mapping")

    for field in ("name", "description"):
        value = metadata.get(field)
        if not isinstance(value, str) or not value.strip():
            raise SkillMetadataError(f"{path}: frontmatter {field!r} must be a nonempty string")
    return metadata


def load_skill_metadata(path: Path) -> dict[str, str]:
    metadata = parse_frontmatter(path)
    if metadata["name"] != path.parent.name:
        raise SkillMetadataError(
            f"{path}: frontmatter name {metadata['name']!r} must match "
            f"parent directory {path.parent.name!r}"
        )
    return metadata


def check_unique_names(skills: list[tuple[Path, dict[str, str]]]) -> None:
    paths_by_name: dict[str, Path] = {}
    for path, metadata in skills:
        name = metadata["name"]
        previous = paths_by_name.get(name)
        if previous is not None:
            raise SkillMetadataError(
                f"duplicate skill name {name!r}: {previous} and {path}"
            )
        paths_by_name[name] = path


def discover_skills(root: Path = SKILLS_ROOT) -> list[tuple[Path, dict[str, str]]]:
    directories = sorted(root.glob("kerberator-*"))
    if not directories:
        raise SkillMetadataError(f"{root}: no Kerberator skill directories found")

    skills = []
    for directory in directories:
        path = directory / "SKILL.md"
        if not path.is_file():
            raise SkillMetadataError(f"{path}: skill metadata file is missing")
        skills.append((path, load_skill_metadata(path)))
    check_unique_names(skills)
    return skills


class SkillDiscoveryMetadataTests(unittest.TestCase):
    def test_every_kerberator_skill_has_discoverable_metadata(self):
        try:
            skills = discover_skills()
        except SkillMetadataError as exc:
            self.fail(f"Kerberator skill discovery failed: {exc}")
        self.assertTrue(skills, "No Kerberator skills were validated")

    def test_missing_frontmatter_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kerberator-example" / "SKILL.md"
            path.parent.mkdir()
            path.write_text("# No metadata\n", encoding="utf-8")
            with self.assertRaisesRegex(SkillMetadataError, "missing YAML frontmatter"):
                load_skill_metadata(path)

    def test_unquoted_colon_description_fixture_is_rejected(self):
        with self.assertRaisesRegex(
            SkillMetadataError,
            r"unquoted_description_colon\.md: invalid YAML frontmatter",
        ):
            load_skill_metadata(COLON_FIXTURE)

    def test_required_metadata_must_be_nonempty_strings(self):
        cases = (
            ("name: ''\ndescription: A description\n", "name"),
            ("name: kerberator-example\ndescription: ''\n", "description"),
        )
        for frontmatter, field in cases:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "kerberator-example" / "SKILL.md"
                path.parent.mkdir()
                path.write_text(f"---\n{frontmatter}---\n", encoding="utf-8")
                with self.assertRaisesRegex(SkillMetadataError, field):
                    load_skill_metadata(path)

    def test_name_must_match_parent_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kerberator-example" / "SKILL.md"
            path.parent.mkdir()
            path.write_text(
                "---\nname: another-skill\ndescription: A description\n---\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(SkillMetadataError, "must match parent directory"):
                load_skill_metadata(path)

    def test_duplicate_names_are_rejected(self):
        first = Path("/skills/one/kerberator-example/SKILL.md")
        second = Path("/skills/two/kerberator-example/SKILL.md")
        metadata = {"name": "kerberator-example", "description": "A description"}
        with self.assertRaisesRegex(SkillMetadataError, "duplicate skill name"):
            check_unique_names([(first, metadata), (second, metadata)])


if __name__ == "__main__":
    unittest.main()
