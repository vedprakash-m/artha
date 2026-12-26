"""The private archive artifact name shared by vault and restore guards."""

DOMAIN = "mychronicles_inventory"


def private_artifact(value: str) -> bool:
    name = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return name == DOMAIN or name.startswith(DOMAIN + ".")
