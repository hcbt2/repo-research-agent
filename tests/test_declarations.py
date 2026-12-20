from repo_research.fact_extractors import compare


def test_declaration_needs_the_right_section_and_no_extra_inference():
    source = '[tool.demo]\nbuild-backend = "fake"\n[build-system]\nbuild-backend = "hatchling.build"'
    def check(line, statement):
        return compare("pyproject.toml", source, line, line, statement)
    assert check(2, "Build backend is fake.") is None
    assert check(4, "The build backend is setuptools.build_meta.") is False
    assert check(4, "The build backend is hatchling.build.") is True
    assert check(4, "The build backend is hatchling.build and is safe.") is None


def test_static_only():
    assert compare("setup.py", "setup(python_requires=compute())", 1, 1, "Python >=3.9") is None
    assert compare("setup.cfg", "[options]\npython_requires = >=3.9", 2, 2, "Python >3.9") is False
    assert compare("pyproject.toml", '[project]\ndependencies = ["demo>=1"]', 2, 2, "Depends on demo>=1")
