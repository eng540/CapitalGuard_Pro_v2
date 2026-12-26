from capitalguard.application.services.identity_service import IdentityService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.repository import UserRepository


def test_public_ref_is_opaque_and_typed():
    ref = IdentityService.public_ref("rec")

    assert ref.startswith("REC-")
    assert len(ref) == 30
    assert ref != IdentityService.public_ref("rec")


def test_scoped_sequences_are_independent_by_owner(db_session):
    # Unique telegram ids per run: find_or_create returns a pre-existing
    # row (with its old codes, allocating nothing) when the id is already
    # present, so fixed ids shared with the rest of the suite made the
    # consecutive-code assertions depend on which tests ran first under
    # pytest-randomly (CI 2026-12-26).  Fresh ids guarantee all four
    # users — and therefore all four code allocations — happen here.
    from uuid import uuid4
    base = 10**12 + (uuid4().int % 10**11)
    repository = UserRepository(db_session)
    analyst_one = repository.find_or_create(telegram_id=base + 1, user_type=UserType.ANALYST)
    analyst_two = repository.find_or_create(telegram_id=base + 2, user_type=UserType.ANALYST)
    trader_one = repository.find_or_create(telegram_id=base + 3, user_type=UserType.TRADER)
    trader_two = repository.find_or_create(telegram_id=base + 4, user_type=UserType.TRADER)

    first_one = IdentityService.recommendation_identity(db_session, analyst_one.id)
    second_one = IdentityService.recommendation_identity(db_session, analyst_one.id)
    first_two = IdentityService.recommendation_identity(db_session, analyst_two.id)
    trade_one = IdentityService.trade_identity(db_session, trader_one.id)
    trade_two = IdentityService.trade_identity(db_session, trader_two.id)

    # Global/scoped counters are shared state: under pytest-randomly a
    # prior test may legitimately have allocated values (CI 2026-12-26:
    # trader_one got USR-000004, not USR-000003).  The contract is
    # consecutive allocation within a scope and independence across
    # scopes, not a pristine database — assert exactly that.
    # Interleave the second owner's allocations before re-allocating for
    # the first: independence means owner two's sequence advances on its
    # own and never moves owner one's next value (and vice versa).
    second_two = IdentityService.recommendation_identity(db_session, analyst_two.id)
    trade_two_again = IdentityService.trade_identity(db_session, trader_two.id)
    third_one = IdentityService.recommendation_identity(db_session, analyst_one.id)
    trade_one_again = IdentityService.trade_identity(db_session, trader_one.id)
    assert second_one[1] == first_one[1] + 1
    assert second_two[1] == first_two[1] + 1
    assert third_one[1] == second_one[1] + 1
    assert trade_two_again[1] == trade_two[1] + 1
    assert trade_one_again[1] == trade_one[1] + 1
    analyst_numbers = [int(analyst_one.analyst_code.removeprefix("AN-")),
                       int(analyst_two.analyst_code.removeprefix("AN-"))]
    user_numbers = [int(u.user_code.removeprefix("USR-")) for u in
                    (analyst_one, analyst_two, trader_one, trader_two)]
    assert analyst_numbers[1] == analyst_numbers[0] + 1
    assert user_numbers == list(range(user_numbers[0], user_numbers[0] + 4))


def test_display_ref_requires_scope_context():
    assert IdentityService.display_ref("AN-000001", "R", 7) == "AN-000001/R-000007"
    assert IdentityService.display_ref("USR-000002", "T", 8) == "USR-000002/T-000008"
