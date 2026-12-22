"""Guest-list master links vs paid-ticket promoter attribution."""
from unittest.mock import patch

from config import rules
import tao_portal
import ticketsauce


GUEST_LIST_MASTER = (
    "https://tickets.taogroup.com/promoter/6590a01b-47ac-48eb-9781-53230ad120d9"
    "?utm_source=promoter&utm_id=6590a01b23484488917953230ad120d9"
)
GUEST_LIST_UTM = "6590a01b23484488917953230ad120d9"
PLAYMAKER_TICKET_MASTER = (
    "https://tickets.taogroup.com/promoter/68d79ff5-3d04-4198-83d7-00330a1e6107"
    "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
)
PLAYMAKER_TICKET_UTM = "68d79ff587c84397b19f00330a1e6107"
GUESTLISTGO_TICKET_MASTER = "https://tickets.taogroup.com/promoter/659390be-4fe8-4e07-8eb6-367c0ad120d9"
PASS = "https://tickets.taogroup.com/e/guest-list-omnia-nc-10-17-2026/tickets"
TICKET = "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"
PLAYMAKER_RAW = {"source": "playmaker"}
WEBSITE_RAW = {}  # Gmail-parsed playmakerentertainment.com notice drops Source
GUESTLISTGO_RAW = {"source": "guestlistgo"}
POSH_RAW = {"source": "Posh", "posh": {"order_number": "123"}}
POSH_PLAYMAKER_RAW = {"source": "Posh", "brand": "playmaker", "posh": {"order_number": "456"}}
ALL_SOURCES = (PLAYMAKER_RAW, WEBSITE_RAW, GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW, None)
TICKET_GUESTLISTGO_SOURCES = (GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW)


def test_guest_list_master_is_the_same_for_every_source():
    assert rules.TAO_PROMOTER_URL == GUEST_LIST_MASTER
    assert rules.TAO_PROMOTER_UTM_ID == GUEST_LIST_UTM
    for raw in ALL_SOURCES:
        assert ticketsauce.promoter_master_url(raw) == GUEST_LIST_MASTER


def test_guest_list_pass_links_carry_the_new_utm_for_every_source():
    tagged = PASS + "?utm_source=promoter&utm_id=" + GUEST_LIST_UTM
    old_playmaker = PASS + "?utm_source=promoter&utm_id=" + PLAYMAKER_TICKET_UTM
    for raw in ALL_SOURCES:
        assert ticketsauce.guest_list_link(PASS, raw) == tagged
        assert ticketsauce.promoter_link(PASS, raw) == tagged
        assert ticketsauce.guest_list_link(old_playmaker, raw) == tagged
        assert ticketsauce.guest_list_link(GUEST_LIST_MASTER, raw) == GUEST_LIST_MASTER
        assert ticketsauce.guest_list_link(PLAYMAKER_TICKET_MASTER, raw) == GUEST_LIST_MASTER
        assert "68d79ff5" not in ticketsauce.guest_list_link(PASS, raw)
        assert "659390be" not in ticketsauce.guest_list_link(PASS, raw)


def test_ticket_masters_keep_the_previous_source_split():
    assert rules.PLAYMAKER_TAO_PROMOTER_URL == PLAYMAKER_TICKET_MASTER
    assert rules.GUESTLISTGO_TAO_TICKET_URL == GUESTLISTGO_TICKET_MASTER
    assert ticketsauce.ticket_master_url(PLAYMAKER_RAW) == PLAYMAKER_TICKET_MASTER
    assert ticketsauce.ticket_master_url(WEBSITE_RAW) == PLAYMAKER_TICKET_MASTER
    for raw in TICKET_GUESTLISTGO_SOURCES:
        assert ticketsauce.ticket_master_url(raw) == GUESTLISTGO_TICKET_MASTER


def test_playmaker_ticket_links_carry_the_playmaker_utm():
    tagged = TICKET + "?utm_source=promoter&utm_id=" + PLAYMAKER_TICKET_UTM
    assert ticketsauce.ticket_link(TICKET, PLAYMAKER_RAW) == tagged
    assert ticketsauce.ticket_link(TICKET, WEBSITE_RAW) == tagged
    assert ticketsauce.promoter_link(TICKET, PLAYMAKER_RAW) == tagged
    assert ticketsauce.ticket_link(tagged, PLAYMAKER_RAW) == tagged
    assert ticketsauce.ticket_link(PLAYMAKER_TICKET_MASTER, PLAYMAKER_RAW) == PLAYMAKER_TICKET_MASTER
    assert ticketsauce.ticket_link(GUESTLISTGO_TICKET_MASTER, PLAYMAKER_RAW) == PLAYMAKER_TICKET_MASTER
    assert GUEST_LIST_UTM not in ticketsauce.ticket_link(TICKET, PLAYMAKER_RAW)


def test_posh_and_guestlistgo_ticket_links_do_not_keep_the_playmaker_utm():
    tagged = TICKET + "?utm_source=promoter&utm_id=" + PLAYMAKER_TICKET_UTM
    for raw in TICKET_GUESTLISTGO_SOURCES:
        assert ticketsauce.ticket_link(tagged, raw) == TICKET
        assert ticketsauce.ticket_link(TICKET, raw) == TICKET
        assert ticketsauce.promoter_link(TICKET, raw) == TICKET
        assert ticketsauce.ticket_link(PLAYMAKER_TICKET_MASTER, raw) == GUESTLISTGO_TICKET_MASTER
        assert PLAYMAKER_TICKET_UTM not in ticketsauce.ticket_link(tagged, raw)
        assert GUEST_LIST_UTM not in ticketsauce.ticket_link(TICKET, raw)


def test_guestlistgo_ticket_utm_is_appended_only_when_configured():
    with patch.object(ticketsauce, "PROMOTER_UTM_ID", "newtrackingid0001"):
        tagged = ticketsauce.ticket_link(TICKET, GUESTLISTGO_RAW)
        playmaker = ticketsauce.ticket_link(TICKET, PLAYMAKER_RAW)
        guest_list = ticketsauce.guest_list_link(PASS, GUESTLISTGO_RAW)
    assert tagged == TICKET + "?utm_source=promoter&utm_id=newtrackingid0001"
    assert playmaker == TICKET + "?utm_source=promoter&utm_id=" + PLAYMAKER_TICKET_UTM
    assert guest_list == PASS + "?utm_source=promoter&utm_id=" + GUEST_LIST_UTM
    assert ticketsauce.ticket_link(TICKET, GUESTLISTGO_RAW) == TICKET


def test_non_tao_ticket_links_are_left_alone():
    xs = "https://booketing.com/microsite/playmaker/event/719/1115/calvin-harris?eventcode=EVE111500020261231"
    for raw in ALL_SOURCES:
        assert ticketsauce.ticket_link(xs, raw) == xs
        assert ticketsauce.guest_list_link(xs, raw) == xs
        assert ticketsauce.promoter_link(xs, raw) == xs


def test_booking_uses_the_guest_list_master_for_every_source():
    for raw in (PLAYMAKER_RAW, GUESTLISTGO_RAW, POSH_RAW, POSH_PLAYMAKER_RAW):
        with tao_portal.using_signup(raw):
            assert tao_portal.current_promoter_url() == GUEST_LIST_MASTER
    assert tao_portal.current_promoter_url() == tao_portal.TAO_PROMOTER_URL
