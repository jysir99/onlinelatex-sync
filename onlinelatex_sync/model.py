"""Project tree model."""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import NotFoundError, ProtocolError


def path_join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def path_parent(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def path_name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def normalise_path(path: str) -> str:
    path = path.replace("\\", "/").strip()
    while path.startswith("/"):
        path = path[1:]
    parts = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"path escapes the project: {path!r}")
        parts.append(part)
    return "/".join(parts)


@dataclass
class Entity:
    id: str
    name: str
    kind: str  # "doc" | "file" | "folder"
    path: str
    parent_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "path": self.path,
            "parent_id": self.parent_id,
        }


@dataclass
class ProjectTree:
    root_id: str
    entities: dict[str, Entity] = field(default_factory=dict)
    by_id: dict[str, Entity] = field(default_factory=dict)

    @classmethod
    def from_project(cls, project: dict) -> "ProjectTree":
        root_folders = project.get("rootFolder") or []
        if not root_folders:
            raise ProtocolError("project response has no rootFolder")
        root = root_folders[0]
        tree = cls(root_id=root.get("_id", ""))
        tree._walk_folder(root, "", root.get("_id"))
        return tree

    def _walk_folder(self, folder: dict, prefix: str, parent_id: str | None) -> None:
        for doc in folder.get("docs") or []:
            self._add(Entity(
                id=doc.get("_id") or doc.get("id"),
                name=doc.get("name", ""),
                kind="doc",
                path=path_join(prefix, doc.get("name", "")),
                parent_id=parent_id,
            ))
        for ref in folder.get("fileRefs") or []:
            self._add(Entity(
                id=ref.get("_id") or ref.get("id"),
                name=ref.get("name", ""),
                kind="file",
                path=path_join(prefix, ref.get("name", "")),
                parent_id=parent_id,
            ))
        for sub in folder.get("folders") or []:
            sub_path = path_join(prefix, sub.get("name", ""))
            folder_entity = Entity(
                id=sub.get("_id") or sub.get("id"),
                name=sub.get("name", ""),
                kind="folder",
                path=sub_path,
                parent_id=parent_id,
            )
            self._add(folder_entity)
            self._walk_folder(sub, sub_path, folder_entity.id)

    def _add(self, entity: Entity) -> None:
        if not entity.id:
            raise ProtocolError(f"entity without id in project tree: {entity}")
        self.entities[entity.path] = entity
        self.by_id[entity.id] = entity

    # -- lookups ---------------------------------------------------------
    def get(self, path: str) -> Entity | None:
        return self.entities.get(normalise_path(path))

    def require(self, path: str) -> Entity:
        normalised = normalise_path(path)
        entity = self.entities.get(normalised)
        if entity is None:
            raise NotFoundError(f"remote path not found: {normalised}")
        return entity

    def require_doc(self, path: str) -> Entity:
        entity = self.require(path)
        if entity.kind != "doc":
            raise NotFoundError(f"not an editable document: {path} ({entity.kind})")
        return entity

    def require_folder(self, path: str) -> Entity:
        normalised = normalise_path(path)
        if not normalised:
            return Entity(id=self.root_id, name="", kind="folder", path="")
        entity = self.require(normalised)
        if entity.kind != "folder":
            raise NotFoundError(f"not a folder: {path}")
        return entity

    def parent_id_for(self, path: str) -> str:
        """Return the folder id that should contain ``path``."""
        parent_path = path_parent(normalise_path(path))
        if not parent_path:
            return self.root_id
        return self.require_folder(parent_path).id

    def children(self, folder_path: str) -> list[Entity]:
        prefix = normalise_path(folder_path)
        prefix_with_slash = prefix + "/" if prefix else ""
        result = []
        for path, entity in self.entities.items():
            if not path.startswith(prefix_with_slash):
                continue
            rest = path[len(prefix_with_slash):]
            if rest and "/" not in rest:
                result.append(entity)
        result.sort(key=lambda e: (e.kind != "folder", e.name.lower()))
        return result

    def all_docs(self) -> list[Entity]:
        return sorted(
            (e for e in self.entities.values() if e.kind == "doc"),
            key=lambda e: e.path,
        )

    def all_files(self) -> list[Entity]:
        return sorted(
            (e for e in self.entities.values() if e.kind == "file"),
            key=lambda e: e.path,
        )

    def all_folders(self) -> list[Entity]:
        return sorted(
            (e for e in self.entities.values() if e.kind == "folder"),
            key=lambda e: e.path,
        )

    def to_listing(self) -> list[dict]:
        return [e.to_dict() for e in sorted(self.entities.values(), key=lambda x: x.path)]
