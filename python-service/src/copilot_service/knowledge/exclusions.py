from dataclasses import dataclass
from pathlib import Path, PurePosixPath


_EXCLUDED_DIRECTORIES = {".git", ".obsidian"}


@dataclass(frozen=True, slots=True)
class ExclusionRules:
    meeting_output_directory: Path | None = None
    user_patterns: tuple[str, ...] = ()

    def is_excluded(self, path: Path, *, root: Path) -> bool:
        try:
            relative = path.absolute().relative_to(root.absolute())
        except ValueError:
            return True
        if any(part in _EXCLUDED_DIRECTORIES for part in relative.parts):
            return True
        name = path.name
        if name.startswith(".") or name.endswith(("~", ".tmp", ".swp", ".part")):
            return True
        if self.meeting_output_directory is not None:
            try:
                path.resolve(strict=False).relative_to(
                    self.meeting_output_directory.resolve(strict=False)
                )
            except ValueError:
                pass
            else:
                return True
        pure = PurePosixPath(relative.as_posix())
        return any(pure.match(pattern) for pattern in self.user_patterns)
