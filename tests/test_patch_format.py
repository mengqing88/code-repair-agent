"""Only hunk metadata is repaired; actual Git scope/context checks remain mandatory."""
import hashlib
import json
import subprocess

import pytest

from code_repair.patch_format import recount_hunks
from code_repair.repair_tools import apply_patch, PatchFormatError, RepairToolError
from code_repair.repair_state import create_initial_state
from code_repair.repair_workflow import llm_propose_patch


BAD = '--- a/target.py\n+++ b/target.py\n@@ -1,9 +1,12 @@\n-value = 1\n+value = 2\n'
GOOD = BAD.replace('-1,9 +1,12', '-1,1 +1,1')


def test_model_candidate_counts_are_canonical_before_hash_and_real_git_application(tmp_path):
    source = tmp_path / 'target.py'
    source.write_text('value = 1\n', encoding='utf-8')
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    with pytest.raises(PatchFormatError):
        apply_patch(BAD, workspace_root=tmp_path, allowed_paths=('.',))
    state = create_initial_state('count', {'type':'python_file'}, 'Python 默认值应为二')
    result = llm_propose_patch(state, model_call=lambda _: json.dumps({
        'diagnosis':'修复默认值','patch_diff':BAD,'clarification_required':False,'clarification_reasons':[],'question':''}))
    assert result['patch_diff'] == GOOD
    assert result['patch_hash'] == hashlib.sha256(GOOD.encode()).hexdigest()
    apply_patch(result['patch_diff'], workspace_root=tmp_path, allowed_paths=('.',))
    assert source.read_text(encoding='utf-8') == 'value = 2\n'


def test_recount_preserves_all_edit_bytes_and_supports_multifile_crlf():
    patch = BAD + BAD.replace('target.py','second.py')
    corrected, count = recount_hunks(patch)
    assert corrected == GOOD + GOOD.replace('target.py','second.py') and count == 2
    assert [line for line in patch.splitlines(True) if not line.startswith('@@')] == [
        line for line in corrected.splitlines(True) if not line.startswith('@@')]
    assert recount_hunks(BAD.replace('\n','\r\n')) == (GOOD.replace('\n','\r\n'),1)
    assert recount_hunks(GOOD) == (GOOD,0)
    assert recount_hunks('--- a/target.py\n+++ b/target.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n')[-1] == 0


@pytest.mark.parametrize('patch', [BAD+'\n@@ -2,3 +2,4 @@\n-old\n+new\n',
    BAD.replace('-value = 1','value = 1'), BAD.replace('-value = 1','```'),
    '--- a/target.py\n+++ b/target.py\n@@ -1,2 +1,3 @@\n'])
def test_ambiguous_body_is_not_inferred_or_partially_repaired(patch):
    assert recount_hunks(patch) == (patch,0)


def test_wrong_context_and_protected_paths_still_rejected(tmp_path):
    (tmp_path/'target.py').write_text('value = 99\n',encoding='utf-8')
    subprocess.run(['git','init','-q',str(tmp_path)],check=True)
    fixed,_ = recount_hunks(BAD)
    with pytest.raises(PatchFormatError,match='patch does not apply'):
        apply_patch(fixed, workspace_root=tmp_path, allowed_paths=('.',))
    assert (tmp_path/'target.py').read_text(encoding='utf-8') == 'value = 99\n'
    for path in ('tests/test_target.py','../outside.py','.env'):
        patch,_ = recount_hunks(BAD.replace('target.py',path))
        with pytest.raises(RepairToolError):
            apply_patch(patch, workspace_root=tmp_path, allowed_paths=('.',))
