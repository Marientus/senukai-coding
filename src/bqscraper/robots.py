from protego import Protego

ROBOTS_AGENT = "bqscraper"


def robots_can_fetch(
    robots_txt: str | None,
    url: str,
    *,
    status_code: int | None,
    user_agent: str = ROBOTS_AGENT,
) -> bool:
    if robots_txt is None or status_code is None or not 200 <= status_code < 300:
        return False

    return bool(Protego.parse(robots_txt).can_fetch(url, user_agent))
