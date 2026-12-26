import mistune

from cv_job_match.resume_pdf import ResumeRenderer, render_resume_pdf


def test_resume_renderer_adds_rules_only_after_second_level_headings() -> None:
    markdown = mistune.create_markdown(renderer=ResumeRenderer())

    html = markdown("# Title\n\n## Experience\n\n### Role\n\n## Skills")

    assert html.count("<hr") == 2
    assert "<h2>Experience</h2>\n<hr" in html
    assert "<h2>Skills</h2>\n<hr" in html


def test_resume_renderer_spaces_paragraphs_and_lists_and_preserves_numbering() -> None:
    markdown = mistune.create_markdown(renderer=ResumeRenderer())

    html = markdown("Summary\n\n- Skill\n\n3. Project")

    assert '<p style="line-height: 1.5">' in html
    assert '<ul style="line-height: 1.5">' in html
    assert '<ol style="line-height: 1.5" start="3">' in html


def test_render_resume_pdf_embeds_cyrillic_and_preserves_links() -> None:
    document = render_resume_pdf(
        "# Резюме\n\n- **Опыт** и *навыки*\n- ***Проекты***\n- [Details](details.md)"
    )

    assert isinstance(document, bytes)
    assert document.count(b"/FontFile2") == 4
    assert b"<0420>" in document  # Cyrillic capital Er in the Unicode character map.
    assert b"/URI (details.md)" in document
