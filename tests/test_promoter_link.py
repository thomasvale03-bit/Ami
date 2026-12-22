"""Source-aware TAO promoter master links and TicketSauce tracking tags."""
from unittest.mock import patch

from config import rules
import tao_portal
import ticketsauce


GUESTLISTGO_MASTER = "https://tickets.taogroup.com/promoter/659390be-4fe8-4e07-8eb6-367c0ad120d9"
PLAYMAKER_MASTER = (
    "https://tickets.taogroup.com/promoter/68d79ff5-3d04-4198-83d7-00330a1e6107"
    "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
)
PLAYMAKER_UTM = "68d79ff587c84397b19f00330a1e6107"
EVENT = "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"
PLAYMAKER_RAW = {"source": "playmaker"}
WEBSITE_RAW = {}  # Gmail-parsed playmakerentertainment.com notice drops Source
GUESTLISTGO_RAW = {"source": "guestlistgo"}
POSH_RAW = {"source": "Posh", "posh": {"order_number": "123"}}
POSH_PLAYMAKER_RAW = {"source": "Posh", "brand": "playmaker", "posh": {"order_number": "456"}}


def test_master_links_are_the_two_source_accounts():
    assert rules.TAO_PROMOTER_URL == GUESTLISTGO_MASTER
    assert rules.PLAYMAKER_TAO_PROMOTER_URL == PLAYMAKER_MASTER
    assert ticketsauce.promoter_master_url(PLAYMAKER_RAW) == PLAYMAKER_MASTER
    assert ticketsauce.promoter_master_url(WEBSITE_RAW) == PLAYMAKER_MASTER
    assert ticketsauce.promoter_master_url(GUESTLISTGO_RAW) == GUESTLISTGO_MASTER
    assert ticketsauce.promoter_master_url(POSH_RAW) == GUESTLISTGO_MASTER
    assert ticketsauce.promoter_master_url(POSH_PLAYMAKER_RAW) == GUESTLISTGO_MASTER


def test_playmaker_event_links_carry_the_playmaker_utm():
    tagged = EVENT + "?utm_source=promoter&utm_id=" + PLAYMAKER_UTM
    assert ticketsauce.promoter_link(EVENT, PLAYMAKER_RAW) == tagged
    assert ticketsauce.promoter_link(EVENT, WEBSITE_RAW) == tagged
    assert ticketsauce.promoter_link(tagged, PLAYMAKER_RAW) == tagged
    assert ticketsauce.promoter_link(PLAYMAKER_MASTER, PLAYMAKER_RAW) == PLAYMAKER_MASTER
    assert ticketsauce.promoter_link(GUESTLISTGO_MASTER, PLAYMAKER_RAW) == PLAYMAKER_MASTER


def test_posh_and_guestlistgo_event_links_do_not_keep_the_playmaker_utm():
    tagged = EVENT + "?utm_source=promoter&utm_id=" + PLAYMAKER_UTM
    for raw in (GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW):
        assert ticketsauce.promoter_link(tagged, raw) == EVENT
        assert ticketsauce.promoter_link(EVENT, raw) == EVENT
        assert ticketsauce.promoter_link(PLAYMAKER_MASTER, raw) == GUESTLISTGO_MASTER
        assert PLAYMAKER_UTM not in ticketsauce.promoter_link(tagged, raw)


def test_guestlistgo_utm_is_appended_only_when_configured():
    with patch.object(ticketsauce, "PROMOTER_UTM_ID", "newtrackingid0001"):
        tagged = ticketsauce.promoter_link(EVENT, GUESTLISTGO_RAW)
        playmaker = ticketsauce.promoter_link(EVENT, PLAYMAKER_RAW)
    assert tagged == EVENT + "?utm_source=promoter&utm_id=newtrackingid0001"
    assert playmaker == EVENT + "?utm_source=promoter&utm_id=" + PLAYMAKER_UTM
    assert ticketsauce.promoter_link(EVENT, GUESTLISTGO_RAW) == EVENT


def test_non_tao_ticket_links_are_left_alone():
    xs = "https://booketing.com/microsite/playmaker/event/719/1115/calvin-harris?eventcode=EVE111500020261231"
    assert ticketsauce.promoter_link(xs, PLAYMAKER_RAW) == xs
    assert ticketsauce.promoter_link(xs, GUESTLISTGO_RAW) == xs


def test_booking_uses_the_source_master_link():
    with tao_portal.using_signup(PLAYMAKER_RAW):
        assert tao_portal.current_promoter_url() == PLAYMAKER_MASTER
    with tao_portal.using_signup(GUESTLISTGO_RAW):
        assert tao_portal.current_promoter_url() == GUESTLISTGO_MASTER
    with tao_portal.using_signup(POSH_RAW):
        assert tao_portal.current_promoter_url() == GUESTLISTGO_MASTER
    assert tao_portal.current_promoter_url() == tao_portal.TAO_PROMOTER_URL
