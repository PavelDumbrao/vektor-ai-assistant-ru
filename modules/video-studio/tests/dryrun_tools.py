"""Call the studio tool handlers directly (no agent) on a job dir: python -I dryrun_tools.py <job>"""
import asyncio, json, os, sys, time
sys.path.insert(0, "/opt/vektor-dev/studio")
os.environ["STUDIO_JOB"] = sys.argv[1]
from studio.tools import probe, watch, cut
from studio import state

def parse(r):
    return r if r.get("is_error") else json.loads(r["content"][0]["text"])

async def main():
    t = time.time(); d = parse(await probe.probe.handler({"path": "in/source.mov"}))
    print("PROBE", round(time.time()-t), "s:", {k: d.get(k) for k in ("video","canvas","words_total","face","loudness")} if "video" in d else d)
    print("  transcript:", (d.get("transcript") or [])[:3]); print("  fillers:", (d.get("fillers") or [])[:5]); print("  pauses:", (d.get("pauses_top") or [])[:3])
    t = time.time(); d = parse(await watch.watch.handler({"video": "in/source.mov"}))
    print("WATCH", round(time.time()-t), "s:", (len(d.get("sheets", [])), len(d.get("full_frames", []))) if "sheets" in d else d)
    print("  unviewed:", len(state.unviewed()))
    t = time.time(); d = parse(await cut.cut.handler({"segments": [{"start": 9.0, "end": 14.5}, {"start": 20.0, "end": 24.0}], "name": "cut"}))
    print("CUT", round(time.time()-t), "s:", {k: d.get(k) for k in ("video","duration","seams","checks","first_words","seams_strip")} if "video" in d else d)
    print("  unviewed latest:", state.unviewed()[:2])

asyncio.run(main())
