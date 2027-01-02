from pathlib import Path
import json
from docforge.figures.atomaestro import assets, prepare
from docforge.html.assets import static
import sys

root = Path(sys.argv[1])
root.mkdir(exist_ok=True)
for name, src in assets().items():
    (root / name).write_bytes(src)
payloads = []
for size in [1.5, 4]:
    obj = prepare(
        root,
        dict(
            symbols=["C", "C"],
            positions=[[-size, 0, 0], [size, 0, 0]],
            atom_indices=[7, 23],
            bonds=[[0, 1]],
            eye=(0, 0, 1),
        ),
    )
    obj["camera"]["up"] = {"x": 0, "y": 1, "z": 0}
    obj["figure"]["data"][-1]["marker"]["color"] = ["#304766", "#304766"]
    payloads.append(obj)
(root / "test.html").write_text(
    '<!doctype html><meta charset="utf-8"><style>'
    + static("workbench.css")
    + """
body{margin:0}.wb-grid{display:grid;grid-template-columns:480px 480px;gap:0}.wb-scene{height:420px}
</style><div class="wb-grid"><div class="wb-scene"></div><div class="wb-scene"></div></div>
<script src="crystal-core.js"></script><script src="atomaestro.js"></script><script>
let selected;
const values="""
    + json.dumps(payloads)
    + """;
const viewers=values.map((p,i)=>DocForgeScene.mount(document.querySelectorAll('.wb-scene')[i],p,(ref,site)=>{selected=site}));
</script>""",
    encoding="utf8",
)
