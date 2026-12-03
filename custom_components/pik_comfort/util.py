"""Small dependency-free helpers shared by the integration."""


def mask_username(username: str) -> str:
    """Mask all but the last three characters of a username."""
    return "***" + username[-3:]
