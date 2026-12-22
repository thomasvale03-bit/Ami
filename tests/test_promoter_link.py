"""Promoter master link and TicketSauce tracking tags."""
from unittest.mock import patch

from config import rules
import ticketsauce


NEW_MASTER = "https://tickets.taogroup.com/promoter/659390be-4fe8-4e07-8eb6-367c0ad120d9"
OLD_UTM = "68d79ff587c84397b19f00330a1e6107"
EVENT = "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"


def test_master_link_is_the_new_clean_promoter_url():
    assert rules.TAO_PROMOTER_URL == NEW_MASTER
    assert ticketsauce.promoter_link(NEW_MASTER) == NEW_MASTER
    tagged_master = NEW_MASTER + "?utm_source=promoter&utm_id=" + OLD_UTM
    assert ticketsauce.promoter_link(tagged_master) == NEW_MASTER


def test_retired_utm_is_stripped_from_event_links():
    tagged = EVENT + "?utm_source=promoter&utm_id=" + OLD_UTM
    assert ticketsauce.promoter_link(tagged) == EVENT
    assert OLD_UTM not in ticketsauce.promoter_link(tagged)


def test_current_utm_is_appended_only_when_configured():
    with patch.object(ticketsauce, "PROMOTER_UTM_ID", "newtrackingid0001"):
        tagged = ticketsauce.promoter_link(EVENT)
    assert tagged == EVENT + "?utm_source=promoter&utm_id=newtrackingid0001"
    assert ticketsauce.promoter_link(EVENT) == EVENT


def test_non_tao_ticket_links_are_left_alone():
    xs = "https://booketing.com/microsite/playmaker/event/719/1115/calvin-harris?eventcode=EVE111500020261231"
    assert ticketsauce.promoter_link(xs) == xs


def test_default_utm_does_not_keep_the_retired_promoter_id():
    assert OLD_UTM not in (ticketsauce.PROMOTER_UTM_ID or "")
    assert "68d79ff5" not in rules.TAO_PROMOTER_URL
