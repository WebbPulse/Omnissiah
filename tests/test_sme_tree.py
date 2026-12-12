"""Tests for the SME tree: the root, team, initiative and project nodes and their parents."""

from collections.abc import Sequence
from dataclasses import replace

import pytest

from omnissiah.core.manifest import parse_manifest
from omnissiah.core.models import Actor, ActorKind
from omnissiah.core.registry import TrackerInitiative, TrackerProject
from omnissiah.core.sme_tree import (
    ROOT_ID,
    NodeKind,
    NodeState,
    SmeTree,
    SmeTreeError,
    build_sme_tree,
    with_issue_teams,
)
from omnissiah.core.team_scopes import ProjectPhase, derive_project_scopes
from tests.fakes import InMemoryTracker

BOT = Actor("app-1", "omnissiah", ActorKind.APP)


def _scope(scope_id: str, kind: str, tracker_id: str, extra: str = "") -> str:
    """Render one manifest scope as YAML."""
    repos = "[]" if kind == "workspace" else f'[{{repo: acme/{scope_id}, paths: ["**"]}}]'
    return (
        f"  - id: {scope_id}\n"
        f"    tracker: {{kind: {kind}, id: {tracker_id}}}\n"
        f"    repos: {repos}\n"
        "    checks: []\n"
        "    model: claude-opus-5-5\n"
        f"{extra}"
    )


MANIFEST_TEXT = "version: 1\nscopes:\n" + "".join(
    [
        _scope("hub", "workspace", "acme"),
        _scope("omni-team", "team", "OMNI"),
        _scope("platform-init", "initiative", "INIT1"),
        _scope("chat-init", "initiative", "INIT2"),
        _scope("modules", "project", "P1"),
        _scope("shop", "project", "P2"),
        _scope("legacy", "project", "P3", "    enabled: false\n"),
        _scope("chat", "project", "P12"),
        _scope("search", "project", "P13"),
    ]
)
PROJECTS = (
    TrackerProject("P1", "Modules", team_keys=frozenset({"PLAT"})),
    TrackerProject("P2", "Shop", team_keys=frozenset({"SHOP"})),
    TrackerProject("P3", "Legacy", team_keys=frozenset({"SHOP"})),
    TrackerProject("P10", "Chat UI", team_keys=frozenset({"OMNI"})),
    TrackerProject("P11", "Old UI", phase=ProjectPhase.COMPLETED, team_keys=frozenset({"omni"})),
    TrackerProject("P12", "Chat backend", team_keys=frozenset({"OMNI"})),
    TrackerProject("P13", "Search", team_keys=frozenset({"OMNI"})),
)
INITIATIVES = (
    TrackerInitiative(
        "INIT1", "Platform", project_ids=frozenset({"P1", "P10"}), lead_team_key="PLAT"
    ),
    TrackerInitiative("INIT2", "Chat", project_ids=frozenset({"P10", "P12"}), lead_team_key="omni"),
)


async def _tracker_tree(initiatives: Sequence[TrackerInitiative] = INITIATIVES) -> SmeTree:
    """Build the tree from a fake tracker holding the projects and initiatives."""
    tracker = InMemoryTracker(BOT)
    for project in PROJECTS:
        tracker.add_project(project)
    for initiative in initiatives:
        tracker.add_initiative(initiative)
    projects = await tracker.list_projects()
    held = await tracker.list_initiatives()
    manifest = derive_project_scopes(parse_manifest(MANIFEST_TEXT), projects)
    return build_sme_tree(manifest, projects, held)


def _parents(tree: SmeTree) -> dict[str, str | None]:
    """Map each node id to its parent id."""
    return {node_id: node.parent_id for node_id, node in tree.nodes.items()}


@pytest.mark.anyio
async def test_every_scope_resolves_a_parent_from_tracker_state() -> None:
    """Projects go under initiatives, then teams; initiatives under a team; teams the hub."""
    tree = await _tracker_tree()
    assert _parents(tree) == {
        "hub": None,
        "omni-team": "hub",
        "platform-init": "omni-team",
        "chat-init": "omni-team",
        "modules": "platform-init",
        "shop": "hub",
        "legacy": "hub",
        "chat": "chat-init",
        "search": "omni-team",
        "omni-team--p10": "platform-init",
        "omni-team--p11": "omni-team",
    }


@pytest.mark.anyio
async def test_a_project_in_several_initiatives_records_the_rest_as_also_in() -> None:
    """The first initiative in tracker order is the parent; the others are kept for consults."""
    tree = await _tracker_tree()
    assert tree.node("omni-team--p10").also_in == ("chat-init",)
    assert tree.node("chat").also_in == ()
    swapped = await _tracker_tree(tuple(reversed(INITIATIVES)))
    assert swapped.node("omni-team--p10").parent_id == "chat-init"
    assert swapped.node("omni-team--p10").also_in == ("platform-init",)


@pytest.mark.anyio
async def test_nodes_carry_their_kind_state_and_tracker_name() -> None:
    """Kinds follow the tracker scope, names come from the tracker, states from the manifest."""
    tree = await _tracker_tree()
    summary = {node_id: (node.kind, node.state, node.name) for node_id, node in tree.nodes.items()}
    assert summary["hub"] == (NodeKind.ROOT, NodeState.ACTIVE, "acme")
    assert summary["omni-team"] == (NodeKind.TEAM, NodeState.ACTIVE, "OMNI")
    assert summary["platform-init"] == (NodeKind.INITIATIVE, NodeState.ACTIVE, "Platform")
    assert summary["modules"] == (NodeKind.PROJECT, NodeState.ACTIVE, "Modules")
    assert summary["legacy"] == (NodeKind.PROJECT, NodeState.OPTED_OUT, "Legacy")
    assert summary["omni-team--p11"] == (NodeKind.PROJECT, NodeState.CONSULTANT, "Old UI")


@pytest.mark.anyio
async def test_the_view_is_plain_nested_data_ordered_by_level_then_name() -> None:
    """The view holds only id, name, kind, state and children, ready to serve as JSON."""
    view = (await _tracker_tree()).view()
    assert set(view) == {"id", "name", "kind", "state", "children"}
    assert (view["id"], view["kind"], view["state"]) == ("hub", "root", "active")
    assert [child["id"] for child in view["children"]] == ["omni-team", "legacy", "shop"]
    team = view["children"][0]
    assert [child["name"] for child in team["children"]] == [
        "Chat",
        "Platform",
        "Old UI",
        "Search",
    ]
    initiative = team["children"][1]
    assert [child["name"] for child in initiative["children"]] == ["Chat UI", "Modules"]


@pytest.mark.anyio
async def test_ancestors_climb_nearest_first_to_the_root() -> None:
    """A project's ancestors run through its initiative and team to the hub."""
    tree = await _tracker_tree()
    assert [node.id for node in tree.ancestors("chat")] == ["chat-init", "omni-team", "hub"]
    assert [node.id for node in tree.ancestors("modules")] == ["platform-init", "omni-team", "hub"]
    assert tree.ancestors("hub") == ()
    with pytest.raises(KeyError):
        tree.ancestors("missing")


@pytest.mark.anyio
async def test_nearest_owner_finds_the_lowest_sme_over_every_owner_that_takes_work() -> None:
    """Routing climbs past consultants and opted-out scopes to a live common SME."""
    tree = await _tracker_tree()

    def owner(*scope_ids: str) -> str | None:
        """Return the nearest owner's id."""
        found = tree.nearest_owner(scope_ids)
        return None if found is None else found.id

    assert owner("modules") == "modules"
    assert owner("modules", "shop") == "hub"
    assert owner("chat", "search") == "omni-team"
    assert owner("omni-team--p11") == "omni-team"
    assert owner("legacy") == "hub"
    assert owner() == "hub"
    consultant = tree.nearest_owner(
        ["omni-team--p11"], states={NodeState.ACTIVE, NodeState.CONSULTANT}
    )
    assert consultant is not None
    assert consultant.id == "omni-team--p11"


def test_a_manifest_without_a_workspace_scope_gets_a_stand_in_root() -> None:
    """The stand-in root holds every top scope but no SME serves it."""
    manifest = parse_manifest("version: 1\nscopes:\n" + _scope("shop", "project", "P2"))
    tree = build_sme_tree(manifest)
    assert tree.root.id == ROOT_ID
    assert tree.root.state is NodeState.UNCONFIGURED
    assert tree.node("shop").parent_id == ROOT_ID
    assert tree.nearest_owner([]) is None


def test_the_tree_does_not_depend_on_scope_or_project_order() -> None:
    """Reversing the manifest's scopes and the tracker's projects builds the same tree."""
    manifest = derive_project_scopes(parse_manifest(MANIFEST_TEXT), PROJECTS)
    reversed_manifest = replace(manifest, scopes=tuple(reversed(manifest.scopes)))
    first = build_sme_tree(manifest, PROJECTS, INITIATIVES)
    second = build_sme_tree(reversed_manifest, reversed(PROJECTS), INITIATIVES)
    assert first.view() == second.view()
    assert first.node("omni-team--p10").also_in == second.node("omni-team--p10").also_in


def test_the_tree_rejects_an_orphaned_derived_scope() -> None:
    """A derived scope whose team scope is gone has no parent to attach to."""
    manifest = parse_manifest("version: 1\nscopes:\n" + _scope("shop", "project", "P2"))
    orphan = replace(manifest.scopes[0], id="gone--p2", derived_from="gone")
    with pytest.raises(SmeTreeError) as raised:
        build_sme_tree(replace(manifest, scopes=(*manifest.scopes, orphan)))
    assert raised.value.problems == ("gone--p2: parent 'gone' is not a scope",)


def test_every_team_scope_parents_its_own_projects_and_initiatives() -> None:
    """With several team scopes, each team's projects and initiatives sit under its own hub."""
    text = "version: 1\nscopes:\n" + "".join(
        [
            _scope("hub", "workspace", "webbpulse"),
            _scope("omni-team", "team", "OMNI"),
            _scope("e2e-team", "team", "E2E"),
            _scope("e2e-init", "initiative", "INIT-E2E"),
            _scope("sandbox", "project", "baad74f1"),
            _scope("other", "project", "P9"),
        ]
    )
    projects = (
        TrackerProject("baad74f1", "Sandbox", team_keys=frozenset({"E2E"})),
        TrackerProject("P9", "Other", team_keys=frozenset({"e2e"})),
    )
    initiatives = (
        TrackerInitiative(
            "INIT-E2E", "Live", project_ids=frozenset({"baad74f1"}), lead_team_key="E2E"
        ),
    )
    tree = build_sme_tree(parse_manifest(text), projects, initiatives)
    assert tree.node("omni-team").parent_id == "hub"
    assert tree.node("e2e-team").parent_id == "hub"
    assert tree.node("e2e-init").parent_id == "e2e-team"
    assert tree.node("sandbox").parent_id == "e2e-init"
    assert tree.node("other").parent_id == "e2e-team"


def test_a_loosely_organised_tree_skips_the_levels_it_lacks() -> None:
    """Sub-initiatives nest under their parent; absent levels fall through to the team hub."""
    text = "version: 1\nscopes:\n" + "".join(
        [
            _scope("hub", "workspace", "webbpulse"),
            _scope("omni-team", "team", "OMNI"),
            _scope("platform", "initiative", "INIT1"),
            _scope("agents", "initiative", "INIT2"),
            _scope("tools", "initiative", "INIT4"),
            _scope("unled", "initiative", "INIT5"),
            _scope("deep", "project", "P1"),
            _scope("loose", "project", "P2"),
            _scope("nested", "project", "P3"),
        ]
    )
    projects = (
        TrackerProject("P1", "Deep"),
        TrackerProject("P2", "Loose", team_keys=frozenset({"OMNI"})),
        TrackerProject("P3", "Nested"),
        TrackerProject("P4", "Held", team_keys=frozenset({"omni"})),
    )
    initiatives = (
        TrackerInitiative("INIT1", "Platform", lead_team_key="OMNI"),
        TrackerInitiative("INIT2", "Agents", project_ids=frozenset({"P1"}), parent_id="INIT1"),
        TrackerInitiative("INIT3", "Unscoped", lead_team_key="OMNI"),
        TrackerInitiative("INIT4", "Tools", project_ids=frozenset({"P3"}), parent_id="INIT3"),
        TrackerInitiative("INIT5", "Unled", project_ids=frozenset({"P4"})),
    )
    tree = build_sme_tree(parse_manifest(text), projects, initiatives)
    assert tree.node("platform").parent_id == "omni-team"
    assert tree.node("agents").parent_id == "platform"
    assert tree.node("deep").parent_id == "agents"
    assert tree.node("loose").parent_id == "omni-team"
    assert tree.node("tools").parent_id == "omni-team"
    assert tree.node("nested").parent_id == "tools"
    assert tree.node("unled").parent_id == "omni-team"


def test_a_looping_initiative_lineage_falls_back_to_the_team() -> None:
    """Initiatives that name each other as parents never form a cycle in the tree."""
    text = "version: 1\nscopes:\n" + "".join(
        [
            _scope("hub", "workspace", "webbpulse"),
            _scope("omni-team", "team", "OMNI"),
            _scope("first", "initiative", "INIT1"),
            _scope("second", "initiative", "INIT2"),
        ]
    )
    initiatives = (
        TrackerInitiative("INIT1", "First", lead_team_key="OMNI", parent_id="INIT2"),
        TrackerInitiative("INIT2", "Second", lead_team_key="OMNI", parent_id="INIT1"),
    )
    tree = build_sme_tree(parse_manifest(text), (), initiatives)
    assert tree.node("first").parent_id == "omni-team"
    assert tree.node("second").parent_id == "omni-team"


def test_a_project_without_teams_takes_the_teams_of_its_issues() -> None:
    """Only projects the tracker gives no team are filled from their issues."""
    projects = (
        TrackerProject("P1", "Teamless"),
        TrackerProject("P2", "Teamed", team_keys=frozenset({"WEB"})),
        TrackerProject("P3", "Empty"),
    )
    filled = with_issue_teams(projects, {"P1": {"OMNI"}, "P2": {"OMNI"}, "P3": set()})
    assert [project.team_keys for project in filled] == [
        frozenset({"OMNI"}),
        frozenset({"WEB"}),
        frozenset(),
    ]
