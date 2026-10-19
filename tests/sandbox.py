"""Shared test helper: keep a ResumeEngine's output out of the real profile.

ResumeEngine() resolves its output folders from the active profile, so a
test that runs generate_cover_letter() on a bare engine wrote
"TESTONLY ... Testco" and "Acme Corp" letters into the real
output/<profile>/ folders on every full run.
"""

import shutil
import tempfile

# Cover letters only: the resume folders are where the cover-letter step
# reads a matching resume's tagline, and tests that cover that write the
# resume there on purpose.
_OUTPUT_ATTRS = (
    "output_cl_json_dir",
    "output_cl_html_dir",
    "output_cl_pdf_dir",
    "output_cl_docx_dir",
)


def redirect_engine_outputs(test_case, engine):
    """Points engine's cover-letter output folders at a temp dir the test
    removes."""
    out = tempfile.mkdtemp(prefix="engine_out_")
    test_case.addCleanup(shutil.rmtree, out, True)
    for attr in _OUTPUT_ATTRS:
        setattr(engine, attr, out)
    return out
