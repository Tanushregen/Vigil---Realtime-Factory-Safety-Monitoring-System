"""The safety equipment the learning loop knows about."""

# name -> (what Claude is told to look for, how many one person wears)
ITEMS = {
    "safety_helmet": ("hard hat / safety helmet (not a cap, hat or hood)", 1),
    "safety_vest": ("high-visibility vest or jacket", 1),
    "safety_gloves": ("protective work gloves", 2),
    "safety_goggles": ("safety goggles or safety glasses (not ordinary spectacles)", 1),
    "face_mask": ("face mask or respirator", 1),
    "ear_protection": ("ear muffs or ear plugs", 1),
    "safety_boots": ("safety boots or safety shoes (not trainers or ordinary shoes)", 2),
    "safety_harness": ("fall-arrest safety harness", 1),
}

ALIASES = {
    "helmet": "safety_helmet", "hard_hat": "safety_helmet", "hardhat": "safety_helmet",
    "vest": "safety_vest", "hi_vis_vest": "safety_vest", "reflective_vest": "safety_vest",
    "high_visibility_vest": "safety_vest", "gloves": "safety_gloves", "glove": "safety_gloves",
    "goggles": "safety_goggles", "safety_glasses": "safety_goggles", "mask": "face_mask",
    "respirator": "face_mask", "ear_muffs": "ear_protection", "earmuffs": "ear_protection",
    "ear_defenders": "ear_protection", "boots": "safety_boots", "safety_shoes": "safety_boots",
    "harness": "safety_harness",
}


def canonical(name: str) -> str:
    """"helmet" and "hard_hat" are one thing: one detector, one set of labels."""
    return ALIASES.get(name, name)
