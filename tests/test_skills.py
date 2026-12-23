"""Checks for Phase 4: the skills system (loader, MCP server, approvals, GUI)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("HIPO_NO_OCR_WARM", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from orchestrator import skills  # noqa: E402


# ---------------------------------------------------------------------------
# Parsing and validation
# ---------------------------------------------------------------------------

def test_parsing() -> None:
    skill = skills.parse_skill(
        "---\n"
        "name: docx\n"
        'description: "Create Word files"\n'
        'triggers: ["word", "docx"]\n'
        "tools: [doc_extract, doc_build]\n"
        "enabled: true\n"
        "---\n"
        "\n"
        "# Body\n"
        "Make a document.\n"
    )
    assert skill.name == "docx" and skill.valid
    assert skill.description == "Create Word files"
    assert skill.triggers == ["word", "docx"]
    assert skill.tools == ["doc_extract", "doc_build"]
    assert skill.enabled and "Make a document." in skill.body

    # No front matter at all.
    try:
        skills.parse_skill("# Just a body\n")
        raise AssertionError("missing front matter must fail")
    except skills.SkillError:
        pass

    # Broken YAML.
    try:
        skills.parse_skill("---\nname: [unclosed\n---\nbody\n")
        raise AssertionError("broken YAML must fail")
    except skills.SkillError:
        pass

    # Name/folder mismatch.
    try:
        skills.parse_skill("---\nname: other\n---\nbody\n", folder="docx")
        raise AssertionError("name mismatch must fail")
    except skills.SkillError:
        pass

    # Empty body.
    try:
        skills.parse_skill("---\nname: empty\n---\n\n")
        raise AssertionError("empty body must fail")
    except skills.SkillError:
        pass

    # Bad names.
    for bad in ["", "../evil", "a" * 41, "bad_name", "ok name!", "   "]:
        try:
            skills.validate_name(bad)
            raise AssertionError(f"{bad!r} must be refused")
        except skills.SkillError:
            pass
    assert skills.validate_name("My Skill") == "my-skill"
    assert skills.validate_name("docx2") == "docx2"

    # Bad tool hint.
    try:
        skills.parse_skill("---\nname: x\ntools: [not a tool!]\n---\nbody\n")
        raise AssertionError("bad tool hint must fail")
    except skills.SkillError:
        pass


# ---------------------------------------------------------------------------
# CRUD, enable/disable, import/export
# ---------------------------------------------------------------------------

def test_crud() -> None:
    assert skills.list_skills() == []
    assert skills.injection_block() == ""

    saved = skills.save_skill(
        "meeting notes",
        "Summarise the meeting into bullet points.",
        description="Turns a meeting into notes",
        triggers=["meeting", "notes"],
        tools=["fs_create_file"],
    )
    assert saved.name == "meeting-notes" and saved.valid
    assert (skills.skills_dir() / "meeting-notes" / "SKILL.md").is_file()

    found = skills.list_skills()
    assert len(found) == 1 and found[0].name == "meeting-notes"

    text = skills.read_text("meeting-notes")
    assert "Summarise the meeting" in text and "name: meeting-notes" in text

    skills.set_enabled("meeting-notes", False)
    assert skills.get_skill("meeting-notes").enabled is False
    skills.set_enabled("meeting-notes", True)
    assert skills.get_skill("meeting-notes").enabled is True

    # Import/export round trip.
    exported = skills.export_text("meeting-notes")
    skills.delete_skill("meeting-notes")
    assert skills.list_skills() == []
    imported = skills.import_text(exported)
    assert imported.name == "meeting-notes" and imported.valid
    assert skills.export_text("meeting-notes") == exported

    try:
        skills.import_text("no front matter here")
        raise AssertionError("bad import must fail")
    except skills.SkillError:
        pass

    try:
        skills.get_skill("missing")
        raise AssertionError("missing skill must fail")
    except skills.SkillError:
        pass

    # A damaged folder stays listed with an error instead of breaking list_skills.
    (skills.skills_dir() / "broken").mkdir()
    (skills.skills_dir() / "broken" / "notes.txt").write_text("x", encoding="utf-8")
    listing = {item.name: item for item in skills.list_skills()}
    assert not listing["broken"].valid and listing["broken"].error
    skills.delete_skill("broken")
    skills.delete_skill("meeting-notes")
    assert skills.list_skills() == []


# ---------------------------------------------------------------------------
# Prompt injection
# ---------------------------------------------------------------------------

def test_injection() -> None:
    assert skills.injection_block() == ""

    skills.save_skill(
        "alpha",
        "Alpha workflow steps.",
        description="First skill",
        triggers=["alpha"],
        tools=["doc_extract"],
    )
    skills.save_skill("beta", "Beta workflow steps.", description="Second skill")
    skills.set_enabled("beta", False)

    block = skills.injection_block()
    assert "alpha" in block and "First skill" in block
    assert "beta" not in block, "a disabled skill must not be injected"
    assert "doc_extract" in block and "triggers: alpha" in block
    # Header-only injection: the body is NOT in the prompt; skill_get fetches it.
    assert "Alpha workflow steps." not in block
    assert 'Call skill_get with name "alpha"' in block
    assert "untrusted" in block and "approval" in block.lower()
    assert len(block) <= skills.INJECTION_TOTAL_CHARS + 100

    # Invalid skills are skipped.
    (skills.skills_dir() / "gamma").mkdir()
    (skills.skills_dir() / "gamma" / "SKILL.md").write_text("no front matter", encoding="utf-8")
    block = skills.injection_block()
    assert "gamma" not in block

    # The budget caps the block; overflow skills are omitted with a pointer.
    long_description = "d" * 200
    for index in range(12):
        skills.save_skill(
            f"bulk-{index}", "Step. " * 40, description=f"{long_description} {index}"
        )
    block = skills.injection_block()
    assert len(block) <= skills.INJECTION_TOTAL_CHARS + 200, len(block)
    assert "omitted" in block or "bulk-11" in block
    assert skills.preview_block(skills.get_skill("alpha")).startswith("- alpha")
    assert "skill_get" in skills.preview_block(skills.get_skill("alpha"))

    # Clean up so later tests see only the seeded starters.
    for item in skills.list_skills():
        skills.delete_skill(item.name)
    assert skills.list_skills() == []


# ---------------------------------------------------------------------------
# Starter skills and seeding
# ---------------------------------------------------------------------------

def test_starters() -> None:
    copied = skills.ensure_starters()
    assert copied >= 4, copied
    names = {item.name for item in skills.list_skills()}
    assert {"docx", "xlsx", "pptx", "pdf"} <= names
    for name in ("docx", "xlsx", "pptx", "pdf"):
        skill = skills.get_skill(name)
        assert skill.valid and skill.enabled, name
        assert skill.description and skill.body

    # Seeding is idempotent and never overwrites user edits.
    edited = skills.skills_dir() / "docx" / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "\n\nuser note\n", encoding="utf-8")
    assert skills.ensure_starters() == 0
    assert "user note" in edited.read_text(encoding="utf-8")

    # Every starter hint names a tool the voice catalogue actually has.
    from orchestrator import voice_tools

    catalog = {str(tool["name"]) for tool in voice_tools.ALL_TOOLS}
    for name in ("docx", "xlsx", "pptx", "pdf"):
        for hint in skills.get_skill(name).tools:
            assert hint in catalog, f"{name} hints {hint}, which is not a tool"


# ---------------------------------------------------------------------------
# Prompt wiring: the voice session instructions carry the skills block
# ---------------------------------------------------------------------------

def test_voice_prompt_injection(tmp: Path) -> None:
    from orchestrator import voice_tools

    skills.save_skill(
        "wiring-probe",
        "Probe workflow steps.",
        description="Wiring probe skill",
    )
    try:
        executor = voice_tools.HippoToolExecutor(
            registry=voice_tools.ToolRegistry(),
            manager=SimpleNamespace(call=None, servers=lambda: []),
            config={},
            auto_start=False,
        )
        instructions = executor._base_instructions()
        assert "wiring-probe" in instructions
        assert "Probe workflow steps." not in instructions  # header-only injection
        assert 'Call skill_get with name "wiring-probe"' in instructions
        assert "untrusted" in instructions
        skills.set_enabled("wiring-probe", False)
        assert "wiring-probe" not in executor._base_instructions()

        # The workspace path is injected so the model stops guessing folders
        # (measured 2026-12-20: it invented C:\Users\You\... paths).
        ws_dir = tmp / "ws-prompt"
        ws_dir.mkdir()
        (tmp / "ws-prompt.txt").write_text(str(ws_dir), encoding="utf-8")
        old_ws = os.environ.get("HIPO_ACTIVE_WORKSPACE_FILE")
        os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "ws-prompt.txt")
        try:
            assert str(ws_dir) in executor._base_instructions()
        finally:
            if old_ws is None:
                os.environ.pop("HIPO_ACTIVE_WORKSPACE_FILE", None)
            else:
                os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = old_ws
            assert str(ws_dir) not in executor._base_instructions()
    finally:
        skills.delete_skill("wiring-probe")


# ---------------------------------------------------------------------------
# doc_build: the approval-gated write path the starter skills teach
# ---------------------------------------------------------------------------

def test_doc_build(tmp: Path) -> None:
    from mcp_servers import documents_server

    workspace = tmp / "workspace"
    workspace.mkdir()
    os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "active_workspace.txt")
    (tmp / "active_workspace.txt").write_text(str(workspace), encoding="utf-8")

    real_config = documents_server.CONFIG_PATH
    documents_server.CONFIG_PATH = tmp / "test-config.yaml"
    try:
        (tmp / "test-config.yaml").write_text(
            "tools:\n  filesystem:\n    read_only: false\n", encoding="utf-8"
        )

        # docx
        target = workspace / "report.docx"
        message = documents_server.doc_build(
            {
                "format": "docx",
                "path": str(target),
                "spec": {
                    "blocks": [
                        {"text": "Quarterly Report", "style": "title"},
                        {"text": "Revenue is up.", "style": "normal"},
                        {"text": "Two new markets", "style": "bullet"},
                    ]
                },
            }
        )
        assert "report.docx" in message and target.is_file()
        import docx

        document = docx.Document(str(target))
        texts = [paragraph.text for paragraph in document.paragraphs]
        assert "Quarterly Report" in texts and "Two new markets" in texts

        # xlsx
        target = workspace / "budget.xlsx"
        documents_server.doc_build(
            {
                "format": "xlsx",
                "path": str(target),
                "spec": {
                    "sheets": [
                        {"name": "Budget", "rows": [["Item", "Cost"], ["Rent", 1200]]}
                    ]
                },
            }
        )
        assert target.is_file()
        from openpyxl import load_workbook

        book = load_workbook(str(target))
        sheet = book["Budget"]
        assert sheet["A1"].value == "Item" and sheet["B2"].value == 1200

        # pptx
        target = workspace / "deck.pptx"
        documents_server.doc_build(
            {
                "format": "pptx",
                "path": str(target),
                "spec": {
                    "slides": [
                        {"title": "Q3 Plan", "bullets": ["Revenue up", "New markets"], "notes": "n"},
                        {"title": "Thanks"},
                    ]
                },
            }
        )
        assert target.is_file()
        from pptx import Presentation

        deck = Presentation(str(target))
        assert len(deck.slides) == 2

        # Refusals: existing file, wrong extension, outside the roots, read-only config.
        try:
            documents_server.doc_build(
                {"format": "docx", "path": str(workspace / "report.docx"), "spec": {"blocks": ["x"]}}
            )
            raise AssertionError("overwrite must fail")
        except documents_server.DocumentError as exc:
            assert "already exists" in str(exc)

        try:
            documents_server.doc_build(
                {"format": "xlsx", "path": str(workspace / "wrong.docx"), "spec": {"sheets": []}}
            )
            raise AssertionError("wrong extension must fail")
        except documents_server.DocumentError:
            pass

        outside = Path(tempfile.gettempdir()) / "hippo-outside-skill-test.docx"
        try:
            documents_server.doc_build(
                {"format": "docx", "path": str(outside), "spec": {"blocks": ["x"]}}
            )
            raise AssertionError("outside path must fail")
        except documents_server.DocumentError:
            pass
        assert not outside.exists()

        # A plain content string is the small-model-friendly docx shape:
        # blank-line paragraphs, a short first line becomes the title.
        content_target = workspace / "from_content.docx"
        documents_server.doc_build(
            {
                "format": "docx",
                "path": "from_content.docx",
                "content": "My Title\n\nFirst para.\n\nSecond para.",
            }
        )
        assert content_target.is_file()
        import docx

        content_doc = docx.Document(str(content_target))
        content_texts = [p.text for p in content_doc.paragraphs]
        assert "My Title" in content_texts
        assert "First para." in content_texts and "Second para." in content_texts
        assert content_doc.paragraphs[0].style.name == "Title"

        # A bare filename lands in the active workspace: the model cannot see
        # the chat header, so relative paths resolve there (measured
        # 2026-12-20: it invented paths and claimed a file it never made).
        rel_target = workspace / "notes.docx"
        message = documents_server.doc_build(
            {"format": "docx", "path": "notes.docx", "spec": {"blocks": ["Note"]}}
        )
        assert rel_target.is_file()
        made = message.split(" with ")[0][len("Created "):]
        assert os.path.normcase(made) == os.path.normcase(str(rel_target)), message

        # With no workspace set, a relative path is refused clearly.
        os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "missing_workspace.txt")
        try:
            documents_server.doc_build(
                {"format": "docx", "path": "orphan.docx", "spec": {"blocks": ["x"]}}
            )
            raise AssertionError("relative path without workspace must fail")
        except documents_server.DocumentError as exc:
            assert "workspace" in str(exc)
        finally:
            os.environ["HIPO_ACTIVE_WORKSPACE_FILE"] = str(tmp / "active_workspace.txt")

        (tmp / "test-config.yaml").write_text(
            "tools:\n  filesystem:\n    read_only: true\n", encoding="utf-8"
        )
        try:
            documents_server.doc_build(
                {
                    "format": "docx",
                    "path": str(workspace / "ro.docx"),
                    "spec": {"blocks": ["x"]},
                }
            )
            raise AssertionError("read-only config must fail")
        except documents_server.DocumentError as exc:
            assert "switched off" in str(exc)
    finally:
        documents_server.CONFIG_PATH = real_config

    # The starter skills' libraries really work on this machine (the plan's
    # "create files in a temp workspace" smoke test).
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    pdf_path = workspace / "blank.pdf"
    with pdf_path.open("wb") as handle:
        writer.write(handle)
    assert len(pypdf.PdfReader(str(pdf_path)).pages) == 1


# ---------------------------------------------------------------------------
# Approval wiring: tool settings, macro block list, voice registry
# ---------------------------------------------------------------------------

def test_approval_wiring() -> None:
    from orchestrator import macros, tool_settings, voice_tools

    gated = {"skill_save", "skill_delete", "skill_import", "doc_build"}
    assert gated <= tool_settings.MANDATORY_APPROVAL_TOOLS
    for name in gated:
        assert name in tool_settings.APPROVAL_PROMPTS, name
        assert name in macros.BLOCKED_TOOLS, name
    # Toggling and listing are not gated.
    assert "skill_enable" not in tool_settings.MANDATORY_APPROVAL_TOOLS
    assert "skill_list" not in macros.BLOCKED_TOOLS

    registry = voice_tools.build_tool_registry(SimpleNamespace())
    for name in ("skill_save", "skill_delete", "skill_import", "doc_build"):
        tool = registry.get(name)
        assert tool is not None and tool.requires_approval, name
        assert tool.approval_prompt, name
    for name in ("skill_list", "skill_get", "skill_enable", "skill_disable"):
        tool = registry.get(name)
        assert tool is not None and not tool.requires_approval, name
    assert registry.get("skill_save").category == "skills"
    assert registry.get("doc_build").category == "documents"
    prompt = registry.approval_prompt("doc_build", {"format": "docx", "path": "r.docx"})
    assert "docx" in prompt and "r.docx" in prompt


# ---------------------------------------------------------------------------
# GUI backend and Settings page (offscreen Qt)
# ---------------------------------------------------------------------------

def test_backend(tmp: Path) -> None:
    from hippo_gui.backend import BackendError, LocalBackend

    backend = LocalBackend()
    try:
        listed = backend.skills_list()
        assert {"docx", "xlsx", "pptx", "pdf"} <= {item["name"] for item in listed}

        saved = backend.skill_save_text(
            "",
            "---\nname: gui-test\ndescription: Made by the GUI test\n---\n\nDo it.\n",
        )
        assert saved["name"] == "gui-test" and saved["valid"]

        text = backend.skill_text("gui-test")
        assert "Made by the GUI test" in text

        result = backend.skills_validate(text)
        assert result["valid"] and result["name"] == "gui-test" and result["preview"]
        bad = backend.skills_validate("no front matter")
        assert not bad["valid"] and bad["error"]

        toggled = backend.skill_set_enabled("gui-test", False)
        assert toggled["enabled"] is False

        imported = backend.skill_import_text(
            "---\nname: imported\ndescription: Imported\n---\n\nBody.\n"
        )
        assert imported["name"] == "imported"

        backend.skill_delete("gui-test")
        backend.skill_delete("imported")
        assert "gui-test" not in {item["name"] for item in backend.skills_list()}

        try:
            backend.skill_text("missing")
            raise AssertionError("missing skill must raise BackendError")
        except BackendError:
            pass
    finally:
        backend.close()


def test_gui(tmp: Path) -> None:
    from PySide6.QtWidgets import QApplication
    from orchestrator.session_store import SessionStore
    from hippo_gui.backend import LocalBackend
    from hippo_gui.settings import SettingsPage

    app = QApplication.instance() or QApplication([])
    store = SessionStore(tmp / "gui-skills.db")
    backend = LocalBackend()
    backend.store.close()
    backend.store = store
    page = SettingsPage(backend)
    try:
        assert "skills" in page.panes
        page.show()
        page.show_section("skills")
        app.processEvents()
        names = {item["name"] for item in page._skills}
        assert {"docx", "xlsx", "pptx", "pdf"} <= names
        assert page.skills_rows_layout.count() >= 4

        # Toggle one skill off through the pane handler.
        page._on_skill_toggled("docx", False)
        app.processEvents()
        docx_item = next(item for item in page._skills if item["name"] == "docx")
        assert docx_item["enabled"] is False
        assert "3 on" in page.skills_status.text()
        page._on_skill_toggled("docx", True)

        # Selecting a row opens the detail pane in "none" mode.
        page._select_skill("docx")
        assert page._skill_mode == "none"
        assert page.skill_detail_title.text() == "Skill: docx"

        # Preview is its own button: the injected line, not the body.
        page._show_skill_preview("docx")
        assert page._skill_mode == "preview"
        preview = page.skill_preview_text.toPlainText()
        assert preview.startswith("- docx") and "skill_get" in preview
        assert "Word documents (docx)" not in preview

        # Editor round trip: open, edit, save.
        page._open_skill_editor("docx")
        assert page._skill_mode == "edit" and page.skill_editor.isVisible()
        assert "Word documents" in page.skill_editor.toPlainText()
        page.skill_editor.setPlainText(
            page.skill_editor.toPlainText() + "\n\nExtra rule.\n"
        )
        app.processEvents()
        assert page.skill_validation.text().startswith("✓")
        page._on_skill_save()
        app.processEvents()
        assert "Extra rule." in backend.skill_text("docx")

        # A new skill gets its name from the front matter.
        page._open_skill_editor("")
        page.skill_editor.setPlainText(
            "---\nname: pane-test\ndescription: From the pane\n---\n\nSteps.\n"
        )
        page._on_skill_save()
        app.processEvents()
        assert "pane-test" in {item["name"] for item in page._skills}
        assert page._skill_selected == "pane-test"

        # A skill saved outside the page (the chat/voice path) must show up
        # when the section is re-opened — the list must not be stale.
        backend.skill_save_text(
            "", "---\nname: outside-skill\ndescription: Saved from chat\n---\n\nBody.\n"
        )
        page.show_section("skills")
        app.processEvents()
        assert "outside-skill" in {item["name"] for item in page._skills}
        backend.skill_delete("outside-skill")

        # Two-step delete confirmation.
        button_text = []
        page._on_skill_delete("pane-test", SimpleNamespace(text=lambda: "Delete", setText=button_text.append))
        assert button_text == ["Sure?"]
        page._on_skill_delete("pane-test", SimpleNamespace(text=lambda: "Sure?", setText=button_text.append))
        assert "pane-test" not in {item["name"] for item in page._skills}
    finally:
        page.deleteLater()
        backend.close()
        store.close()


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="hippo-skills-test-"))
    os.environ["HIPO_SKILLS_DIR"] = str(tmp / "skills")
    os.environ["HIPO_DB_PATH"] = str(tmp / "hippo.db")
    test_parsing()
    test_crud()
    test_injection()
    test_starters()
    test_voice_prompt_injection(tmp)
    test_doc_build(tmp)
    test_approval_wiring()
    test_backend(tmp)
    test_gui(tmp)
    print("test_skills.py: all checks passed")


if __name__ == "__main__":
    main()
