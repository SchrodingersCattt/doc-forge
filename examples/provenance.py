"""Run directly without a manuscript, document backend or pipeline specification."""
from tempfile import TemporaryDirectory
from docforge.provenance import ProvenanceStore, recorded_run

with TemporaryDirectory() as root:
    with recorded_run(root, id="observe") as run:
        run.write_json("raw", "input.json", {"values": [1, 3]})
    with recorded_run(root, id="reduce") as run:
        run.input("data:raw")
        run.write_json("result", "result.json", {"mean": 2})
    store = ProvenanceStore.open(root)
    print(store.trace("data:result").to_dict())
    print(store.impact("data:raw").to_dict())
