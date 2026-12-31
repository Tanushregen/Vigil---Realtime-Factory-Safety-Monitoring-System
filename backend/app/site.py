"""What kind of place the cameras watch: an industrial site or an office.

Set on the Settings page (or SITE_TYPE in .env). It decides what the models are
told about the pictures, and whether protective equipment is checked at all.
"""
from app.detector import config

PROFILES = {
    "industrial": {
        "label": "Industrial site",
        "judge": "You are a strict real-time safety-compliance auditor for factory CCTV. ",
        "compiler": ("The cameras watch an industrial site (shop floor, loading yard, "
                     "storage, gates)."),
        "ppe": True,
    },
    "office": {
        "label": "Office",
        "judge": ("You are a strict real-time safety and security auditor for office CCTV. "
                  "Ordinary office clothing and behaviour is never a violation, and nobody is "
                  "expected to wear protective equipment unless a rule says so. "),
        "compiler": ("The cameras watch an office (reception, open-plan desks, meeting rooms, "
                     "corridors, server room). Protective equipment is not normally worn: never "
                     "add a protective equipment requirement the rule does not state."),
        "ppe": False,
    },
}
DEFAULT = "industrial"


def site_type() -> str:
    return config.SITE_TYPE if config.SITE_TYPE in PROFILES else DEFAULT


def profile() -> dict:
    return PROFILES[site_type()]


def ppe_items() -> list[str]:
    """The protective equipment the scene log checks for. None in an office."""
    return config.SCENE_PPE if profile()["ppe"] else []


def scan_needed_for(zones) -> bool:
    """Whether zones alone are a reason to ask the model: it reads PPE and gate
    states. Entry and overstay alerts are worked out locally."""
    zones = [z for z in zones or [] if z.kind != "desk"]     # desk areas are read locally
    return bool(zones) and (bool(ppe_items()) or any(z.kind in ("gate", "exit") for z in zones))
