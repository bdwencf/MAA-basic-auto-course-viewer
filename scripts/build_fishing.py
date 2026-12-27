from pathlib import Path
import json

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "resource"
PIPELINE = BUNDLE / "pipeline" / "fishing.json"

def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def build():
    claimed_templates = ["fishing/bait_claimed.png", "fishing/bait_claimed_live.png"]
    nodes = {}
    def template(name, file, roi, threshold=0.85, **extra):
        nodes[name] = dict(recognition="TemplateMatch", template="fishing/"+file+".png",
                           roi=roi, threshold=threshold, method=5, action="DoNothing", **extra)
    def both(name, refs, **extra):
        nodes[name] = dict(recognition="And", all_of=refs, action="DoNothing", **extra)

    template("Fishing_HomeTitle", "home_title", [85, 38, 230, 65])
    template("Fishing_HomeStart", "home_start", [975, 490, 195, 155])
    both("Fishing_Home", ["Fishing_HomeTitle", "Fishing_HomeStart"])
    template("Fishing_AvailableIcon", "bait_available", [60, 128, 110, 105], 0.82)
    template("Fishing_ClaimedIcon", "bait_claimed", [55, 125, 120, 100], 0.83)
    template("Fishing_CycleIcon", "spot_cycle", [1145, 370, 75, 75], 0.83)
    template("Fishing_SelectorTab", "selector_tab", [165, 60, 190, 55], 0.86)
    template("Fishing_SelectorOtherTab", "selector_tab_other", [405, 60, 180, 55], 0.86)
    both("Fishing_Selector", ["Fishing_SelectorTab", "Fishing_SelectorOtherTab"])
    template("Fishing_RightArrow", "arrow_right", [1180, 310, 75, 95], 0.84)
    template("Fishing_LeftArrow", "arrow_left", [30, 310, 70, 95], 0.84)
    template("Fishing_Unlocked", "fish_icon", [195, 168, 865, 50], 0.82, order_by="Horizontal", index=0)
    template("Fishing_RightmostUnlocked", "fish_icon", [195, 168, 865, 50], 0.82, order_by="Horizontal", index=-1)
    template("Fishing_Locked", "locked", [150, 420, 980, 70], 0.82)
    nodes["Fishing_CardsVisible"] = dict(recognition="Or", any_of=["Fishing_Unlocked", "Fishing_Locked"])

    nodes["Fishing_Prepare"] = dict(recognition="DirectHit", action="DoNothing",
        next=["Fishing_BaitClaimed", "Fishing_ClaimBait"], timeout=15000, rate_limit=300)
    both("Fishing_BaitClaimed", ["Fishing_Home", "Fishing_ClaimedIcon"],
         next=["Fishing_OpenSelector"], timeout=10000)
    both("Fishing_ClaimBait", ["Fishing_Home", "Fishing_AvailableIcon"],
         box_index=1, next=["Fishing_BaitClaimed", "Fishing_ClaimBait"],
         max_hit=5, post_delay=1000, timeout=12000)
    nodes["Fishing_ClaimBait"].update(action="Click", target=[114, 172, 10, 12])
    both("Fishing_OpenSelector", ["Fishing_Home", "Fishing_CycleIcon"], box_index=1,
         next=["Fishing_ScanRight", "Fishing_LastPageCandidate"], post_delay=1000, timeout=12000)
    nodes["Fishing_OpenSelector"].update(action="Click", target=True)
    both("Fishing_ScanRight", ["Fishing_Selector", "Fishing_RightArrow"], box_index=1,
         next=["Fishing_ScanRight", "Fishing_LastPageCandidate"], max_hit=20,
         post_delay=1000, timeout=10000)
    # Arrows indicate available directions; navigation requires dragging the cards.
    nodes["Fishing_ScanRight"].update(
        action="Swipe", begin=[1010, 360, 8, 8], end=[280, 360, 8, 8], duration=450)
    # Node-level inverse is evaluated by the pipeline runner. Do not put
    # inverse helper references inside And: they only pass recognition params.
    template("Fishing_LastPageCandidate", "arrow_right", [1180, 310, 75, 95],
             0.84, inverse=True, post_delay=450,
             next=["Fishing_ScanRight", "Fishing_LastPageConfirmed"], timeout=10000)
    template("Fishing_LastPageConfirmed", "arrow_right", [1180, 310, 75, 95],
             0.84, inverse=True, next=["Fishing_PageReady"], timeout=10000)
    both("Fishing_PageReady", ["Fishing_Selector", "Fishing_CardsVisible"],
         next=["Fishing_SelectLastUnlocked", "Fishing_SearchLeft"], timeout=10000)
    both("Fishing_SelectLastUnlocked", ["Fishing_Selector", "Fishing_RightmostUnlocked"], box_index=1,
         next=["Fishing_Start"], post_delay=1000, timeout=12000)
    nodes["Fishing_SelectLastUnlocked"].update(action="Click", target=True, target_offset=[45, 200, 0, 0])
    both("Fishing_SearchLeft", ["Fishing_Selector", "Fishing_LeftArrow"],
         box_index=1, next=["Fishing_SelectLastUnlocked", "Fishing_SearchLeft"],
         max_hit=20, post_delay=1000, timeout=10000)
    nodes["Fishing_SearchLeft"].update(
        action="Swipe", begin=[280, 360, 8, 8], end=[1010, 360, 8, 8], duration=450)
    # Verify the selector closed before starting. A click alone is not a catch.
    # Check both scroll edges. The empty-bait route is valid only inside that panel.
    template("Fishing_BaitTop","bait_top",[360,65,194,66],.86)
    template("Fishing_BaitBottom","bait_bottom",[710,582,205,70],.86)
    both("Fishing_BaitPanel", ["Fishing_BaitTop","Fishing_BaitBottom"])
    template("Fishing_UseButton","bait_use",[705,118,163,481],.79,order_by="Vertical",index=0)
    # A stack can run out any number of times. Wait for the panel to close
    # before accepting another bait request, without a task-wide hit limit.
    both("Fishing_UseBait",["Fishing_BaitPanel","Fishing_UseButton"],box_index=1,
         target=True,post_delay=550,
         next=["Fishing_Hook","Fishing_Fight","Fishing_Cast","Fishing_Start"])
    nodes["Fishing_UseBait"]["action"]="Click"
    both("Fishing_CheckEmpty",["Fishing_BaitTop","Fishing_BaitBottom"],post_delay=500,
         next=["Fishing_UseBait","Fishing_OutOfBait","Fishing_Cast","Fishing_Hook","Fishing_Fight"])
    both("Fishing_OutOfBait",["Fishing_BaitTop","Fishing_BaitBottom"],next=["Fishing_Done"])
    bait_routes=["Fishing_UseBait","Fishing_CheckEmpty"]
    both("Fishing_Start", ["Fishing_HomeTitle","Fishing_HomeStart"], box_index=1,
         target=[1072,556,10,10], next=bait_routes+["Fishing_Cast"], post_delay=500)
    nodes["Fishing_Start"]["action"] = "Click"
    template("Fishing_CastText", "cast", [970,555,220,120], .79)
    nodes["Fishing_CastLit"] = dict(recognition="ColorMatch", roi=[1020,601,125,45],
        lower=[[195,160,60]], upper=[[255,255,255]], count=160, method=4)
    both("Fishing_Cast", ["Fishing_CastText","Fishing_CastLit"],
             begin=[1076,574,5,5], end=[1076,326,5,5], duration=300,
             next=["Fishing_Hook","Fishing_Fight"]+bait_routes, rate_limit=35, post_delay=500, timeout=40000)
    nodes["Fishing_Cast"]["action"] = "Swipe"
    template("Fishing_Hook", "hook", [980,552,205,123], .78,
             next=["Fishing_Fight"], pre_delay=720, post_delay=0, rate_limit=60, timeout=10000)
    nodes["Fishing_Hook"].update(action="Click",target=[1078,565,3,3])
    template("Fishing_Fight", "gauge", [350,35,168,69], .79,
             next=["Fishing_Combo","Fishing_Result"], post_delay=0, rate_limit=70, timeout=18000)
    nodes["Fishing_Fight"].update(template=["fishing/gauge.png","fishing/gauge_edge.png"],
                                  threshold=[.79,.80])
    template("Fishing_DirectionPad", "pad", [175,378,126,125], .81)
    template("Fishing_ElementPad", "wind", [985,378,126,125], .81)
    both("Fishing_Combo", ["Fishing_DirectionPad","Fishing_ElementPad"],
         next=["Fishing_Result"], post_delay=0, rate_limit=100, timeout=18000)
    # Keep the current spot between catches. Only an empty bait panel finishes.
    template("Fishing_Result","result",[770,540,290,140],.78,
             target=True,post_delay=600,rate_limit=100,timeout=40000,
             next=bait_routes+["Fishing_Cast","Fishing_Hook","Fishing_Fight","Fishing_Start"])
    nodes["Fishing_Result"]["action"]="Click"
    for name, params in {
        "Fight": {"stage":"fight", "hold_below":0.48, "hold_ms":1180,
                  "stop_at":0.93, "resume_at":0.87, "tap_ms":45, "tap_batch":5,
                  "swing_threshold":0.57, "swing_ms":175,"burst_ms":300, "limit_s":145},
        "Combo": {"stage":"combo","key_ms":125}
    }.items():
        nodes["Fishing_"+name].update(action="Custom",custom_action="FishingControl",custom_action_param=params)
    nodes["Fishing_Prepare"]["next"] += ["Fishing_Fight","Fishing_Hook","Fishing_Combo","Fishing_Result"]+bait_routes+["Fishing_Cast"]
    nodes["Fishing_Prepare"]["rate_limit"] = 70
    nodes["Fishing_Done"] = dict(recognition="DirectHit", action="DoNothing")
    nodes["Fishing_ClaimedIcon"]["template"] = claimed_templates
    nodes["Fishing_ClaimedIcon"]["threshold"] = [0.83] * len(claimed_templates)
    # Explicit timing keeps this bundle independent of an application's defaults.
    for node in nodes.values():
        node.setdefault("pre_delay", 0)
        node.setdefault("post_delay", 150)
        node.setdefault("rate_limit", 250)
        node.setdefault("timeout", 12000)
    save_json(PIPELINE, nodes)
    return nodes


if __name__ == "__main__":
    build()
    print("Updated resource/pipeline/fishing.json")
