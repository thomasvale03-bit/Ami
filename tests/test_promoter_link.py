"""TAO promoter master link and TicketSauce tracking tags for every source."""
from config import rules
import tao_portal
import ticketsauce


MASTER = (
    "https://tickets.taogroup.com/promoter/6590a01b-47ac-48eb-9781-53230ad120d9"
    "?utm_source=promoter&utm_id=6590a01b23484488917953230ad120d9"
)
UTM = "6590a01b23484488917953230ad120d9"
OLD_IDS = ("68d79ff5", "659390be", "68d79ff587c84397b19f00330a1e6107")
EVENT = "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"
TAGGED = EVENT + "?utm_source=promoter&utm_id=" + UTM
PLAYMAKER_RAW = {"source": "playmaker"}
WEBSITE_RAW = {}  # Gmail-parsed playmakerentertainment.com notice drops Source
GUESTLISTGO_RAW = {"source": "guestlistgo"}
POSH_RAW = {"source": "Posh", "posh": {"order_number": "123"}}
POSH_PLAYMAKER_RAW = {"source": "Posh", "brand": "playmaker", "posh": {"order_number": "456"}}
ALL_SOURCES = (PLAYMAKER_RAW, WEBSITE_RAW, GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW, None)


def _assert_new_account(value):
    assert "6590a01b" in value
    for old in OLD_IDS:
        assert old not in value


def test_master_link_is_the_same_for_every_source():
    assert rules.TAO_PROMOTER_URL == MASTER
    assert rules.PLAYMAKER_TAO_PROMOTER_URL == MASTER
    assert rules.TAO_PROMOTER_UTM_ID == UTM
    for raw in ALL_SOURCES:
        assert ticketsauce.promoter_master_url(raw) == MASTER
        _assert_new_account(ticketsauce.promoter_master_url(raw))


def test_event_links_carry_the_new_utm_for_every_source():
    old_playmaker = EVENT + "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
    old_master = "https://tickets.taogroup.com/promoter/659390be-4fe8-4e07-8eb6-367c0ad120d9"
    playmaker_master = (
        "https://tickets.taogroup.com/promoter/68d79ff5-3d04-4198-83d7-00330a1e6107"
        "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
    )
    for raw in ALL_SOURCES:
        assert ticketsauce.promoter_link(EVENT, raw) == TAGGED
        assert ticketsauce.promoter_link(TAGGED, raw) == TAGGED
        assert ticketsauce.promoter_link(old_playmaker, raw) == TAGGED
        assert ticketsauce.promoter_link(MASTER, raw) == MASTER
        assert ticketsauce.promoter_link(old_master, raw) == MASTER
        assert ticketsauce.promoter_link(playmaker_master, raw) == MASTER
        _assert_new_account(ticketsauce.promoter_link(EVENT, raw))


def test_non_tao_ticket_links_are_left_alone():
    xs = "https://booketing.com/microsite/playmaker/event/719/1115/calvin-harris?eventcode=EVE111500020261231"
    for raw in ALL_SOURCES:
        assert ticketsauce.promoter_link(xs, raw) == xs


def test_booking_uses_the_new_master_link_for_every_source():
    for raw in (PLAYMAKER_RAW, GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW):
        with tao_portal.using_signup(raw):
            assert tao_portal.current_promoter_url() == MASTER
    assert tao_portal.current_promoter_url() == tao_portal.TAO_PROMOTER_URL
