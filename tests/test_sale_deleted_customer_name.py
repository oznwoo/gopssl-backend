"""
삭제된 고객의 지난 매출 표시 (#38).

- 소프트 삭제·복구: 원래 이름
- 영구 삭제(고객 행 없음): "삭제된"
- 어느 경우든 매출 합계와 방문 횟수는 그대로
"""
from typing import Dict, List

from models.customer import Customer
from tests.test_sale_normal_flow import put_sale
from tests.test_sale_tenant_isolation import SALE_DATE, create_own_sale

NAME = "shop-a-고객"


def get_ok(client, shop, path: str):
    r = client.get(path, headers=shop.headers)
    assert r.status_code == 200, r.text
    return r.json()


def soft_delete(client, shop) -> None:
    r = client.delete("/customers/{}".format(shop.customer_id), headers=shop.headers)
    assert r.status_code == 200, r.text


def restore(client, shop) -> None:
    r = client.post("/customers/{}/restore".format(shop.customer_id), headers=shop.headers)
    assert r.status_code == 200, r.text


def permanent_delete(client, shop) -> None:
    r = client.delete("/customers/{}/permanent".format(shop.customer_id), headers=shop.headers)
    assert r.status_code == 200, r.text


def totals(client, shop) -> Dict:
    return {
        "daily": get_ok(client, shop, "/sales/statistics/summary/daily?year=2026&month=1"),
        "monthly": get_ok(client, shop, "/sales/statistics/summary/monthly?year=2026&month=1"),
    }


def assert_sales(
    client, shop, sales: List[Dict], name: str, is_deleted: bool, by_customer: bool = True
) -> None:
    """모든 조회 API에서 이름·삭제 여부·금액·방문 횟수를 확인."""
    responses = [
        [get_ok(client, shop, "/sales/{}".format(s["id"])) for s in sales],
        get_ok(client, shop, "/sales/by_date?date={}".format(SALE_DATE)),
    ]
    if by_customer:
        responses.append(get_ok(client, shop, "/sales/by_customer/{}".format(shop.customer_id)))

    expected = {s["id"]: (name, is_deleted, s["total_amount"], s["num_of_visits"]) for s in sales}
    for rows in responses:
        actual = {
            r["id"]: (r["customer_name"], r["is_customer_deleted"], r["total_amount"], r["num_of_visits"])
            for r in rows
        }
        assert actual == expected


def test_soft_deleted_customer_keeps_name_totals_and_visits(client, shop_a):
    sales = [create_own_sale(client, shop_a), create_own_sale(client, shop_a)]
    before = totals(client, shop_a)
    assert before["daily"] == {SALE_DATE: 40000}
    assert [s["num_of_visits"] for s in sales] == [1, 2]

    soft_delete(client, shop_a)

    assert_sales(client, shop_a, sales, NAME, True)
    assert totals(client, shop_a) == before


def test_restored_customer_keeps_name_totals_and_visits(client, shop_a):
    sales = [create_own_sale(client, shop_a), create_own_sale(client, shop_a)]
    before = totals(client, shop_a)

    soft_delete(client, shop_a)
    restore(client, shop_a)

    assert_sales(client, shop_a, sales, NAME, False)
    assert totals(client, shop_a) == before
    assert create_own_sale(client, shop_a)["num_of_visits"] == 3


def test_permanently_deleted_customer_shows_deleted_and_keeps_totals_and_visits(client, shop_a):
    sales = [create_own_sale(client, shop_a), create_own_sale(client, shop_a)]
    before = totals(client, shop_a)

    soft_delete(client, shop_a)
    permanent_delete(client, shop_a)

    # 고객 행이 없으므로 by_customer 는 404
    assert_sales(client, shop_a, sales, "삭제된", True, by_customer=False)
    assert get_ok(client, shop_a, "/sales/{}".format(sales[0]["id"]))["customer_id"] is None
    assert totals(client, shop_a) == before


def test_create_and_update_response_use_name_of_soft_deleted_customer(client, shop_a):
    sale = create_own_sale(client, shop_a)
    soft_delete(client, shop_a)

    updated = put_sale(client, shop_a, sale["id"], shop_a.customer_id, [shop_a.treatment_id])
    created = create_own_sale(client, shop_a)

    assert (updated["customer_name"], updated["is_customer_deleted"], updated["num_of_visits"]) == (NAME, True, 1)
    assert (created["customer_name"], created["is_customer_deleted"], created["num_of_visits"]) == (NAME, True, 2)


def test_soft_deleted_customer_without_name_does_not_break_reads(client, db_session, shop_a):
    """customers.name 은 NULL 일 수 있고 customer_name 은 필수 문자열이라, 그대로 내리면 500 이 된다."""
    sale = create_own_sale(client, shop_a)
    db_session.get(Customer, shop_a.customer_id).name = None
    db_session.commit()
    soft_delete(client, shop_a)

    assert_sales(client, shop_a, [sale], "", True)
