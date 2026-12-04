from pathlib import Path
import pytest

from cap_eval.cli import main
from cap_eval.planning.config import load_mapping, load_plan
from cap_eval.planning.quickstart import preflight


@pytest.mark.parametrize('template', ['script', 'agent', 'hybrid', 'manual'])
def test_init_template(tmp_path, template):
    target = tmp_path / template
    assert main(['init', str(target), '--template', template]) == 0
    config = load_mapping(target / 'eval.yaml')
    assert (target / 'tasks/count-words/prompt.md').is_file()
    assert (target / 'workflow.py').is_file()
    if template == 'script':
        assert preflight(config, target, credentials=False).require_plan()
    elif template == 'manual':
        assert load_plan(target / 'eval.yaml').manifest['tasks'][0]['verifier'] is None
    else:
        assert config['verifier']['rubric'] == './acceptance.md'
        assert (target / 'acceptance.md').is_file()
        assert ('tools' in config['verifier']) == (template == 'hybrid')
    original = (target / 'eval.yaml').read_bytes()
    assert main(['init', str(target), '--template', template]) == 1
    assert (target / 'eval.yaml').read_bytes() == original
