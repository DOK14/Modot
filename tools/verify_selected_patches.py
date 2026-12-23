"""Retained correct/bad patches through the selected core's unchanged copy seam."""
from pathlib import Path
import sys

core=Path(sys.argv[1]).resolve()
output=Path(sys.argv[2]).resolve()
sys.path.insert(0,str(core))
repo=Path(__file__).resolve().parents[1]
sys.path.insert(1,str(repo))
source=repo/'tools/verify_retained_patches.py'
text=source.read_text(encoding='utf8')
text=text.replace('from loop import safe_executor as S, verification_workspace as pool','from loop import safe_executor as S')
old="                    workspace_scope=('retained-regression',name),\n                    populate_workspace=lambda target:S._copy(reference,target,incremental=True),verify_copy=verify)"
assert text.count(old)==1
text=text.replace(old,'                    verify_copy=verify)')
text=text.replace("        pool.finish_scope('retained-regression',name)",'')
sys.argv=[str(source),str(output)]
exec(compile(text,str(source),'exec'),dict(__name__='__main__',__file__=str(source)))
