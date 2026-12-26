from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs, urlsplit

from agentbridge.adapters.seeyon_addressbook import (
    ADDRESSBOOK_CAPABILITIES, SeeyonAddressbookContractMismatch,
)
from agentbridge.adapters.seeyon_addressbook_http import (
    directory_account, directory_list, directory_tree,
)
from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch,
    SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_read_transport import OaPageRequired


BASE = "https://oa.example.test/seeyon/main.do?method=main"
ACCOUNT = "-9876543210123456789"
HOME = f'<input type="hidden" id="accountId" value=""><script>var accountId = "{ACCOUNT}";</script>'


def tree(*entries):
    return "<script>var data = " + json.dumps(entries, ensure_ascii=False) + ";</script>"


def table(*rows, private=False, total=None, pager=""):
    labels = ("单位名称", "职务级别") if private else ("部门", "岗位")
    headers = "".join(f"<th>{name}</th>" for name in ("", "姓名", *labels, "手机号码"))
    total = len(rows) if total is None else total
    return f"""<html><body>
        <table id="hTablememberlist"><tr>{headers}</tr></table>
        <table id="bTablememberlist">{''.join(rows)}</table>
        <script>var noise="共900条"; last('table', 500);</script>
        共 <span>{total}</span> 条 {pager}</body></html>"""


def member(identifier, *, card=False):
    source = (f"""<a onclick="showV3XMemberCard('{identifier}', 1)">张<span>三</span></a>"""
              if card else f'<input type="hidden" name="id" value="{identifier}">张三')
    return f"""<tr><td></td><td>{source}</td><td>研 发 部</td><td>工程师</td>
        <td title="do-not-copy">******<span style="display: none">do-not-copy</span>
        <input value="do-not-copy"><script>doNotCopy()</script></td></tr>"""


class RequestOnlyDirectory:
    request_only = True

    def __init__(self, *pages):
        self.pages = iter(pages)
        self.queries = []

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        if method != "GET" or parsed.netloc != "oa.example.test" or parsed.path != "/seeyon/addressbook.do":
            raise AssertionError("Only fixed same-origin directory GETs are permitted.")
        self.queries.append({k: v[0] for k, v in parse_qs(parsed.query).items()})
        page = next(self.pages)
        return {"url": url, "text": page, "status": 200} if isinstance(page, str) else page

    def invoke(self, name, **arguments):
        capability = "oa.addressbook." + name
        if capability not in ADDRESSBOOK_CAPABILITIES:
            raise AssertionError("Unregistered directory capability")
        return SeeyonCentralAdapter(base_url=BASE).invoke_capability(capability, self, arguments)


class DirectoryDirectReads(unittest.TestCase):
    def test_member_visibility_is_limited_to_confirmed_grid_markup(self):
        row = member(1).replace("<tr>", '<tr class="erow">').replace(
            "******", '<div class="sort" style="text-align:left; width: 123px;">******</div>')
        markup = table(row).replace("<body>", '<body><div class="mxtgrid" style="display:none; width:100%">')
        markup = markup.replace("</body>", "</div></body>")
        result = directory_list(markup, page_size=20)
        self.assertEqual(result["rows"][0]["values"]["手机号码"], "******")
        self.assertNotIn("do-not-copy", str(result))
        group = markup.replace('class="sort"', 'class="cursor-hand sort"').replace(
            "张三", '张三<div class="div-float-right"></div>')
        self.assertEqual(directory_list(group, page_size=20), result)
        with self.assertRaises(OaPageRequired):
            directory_list(group.replace('right"></div>', 'right">internal</div>'), page_size=20)
        for original, replacement in [
            ("******", '******<span class="private">internal</span>'),
            ("******", '******<span>internal</span>'),
            ('class="sort"', 'class="sort masked"'),
            ('class="erow"', 'class="unseen"'),
            ("width: 123px", "width: 0px"),
            ("width:100%", "width:100%;visibility:hidden"),
            ('class="mxtgrid"', 'class="mxtgrid" hidden'),
        ]:
            with self.subTest(replacement=replacement), self.assertRaises(OaPageRequired):
                directory_list(markup.replace(original, replacement), page_size=20)

    def test_server_layout_contains_a_hidden_grid_and_an_auxiliary_document(self):
        for rows in [(), (member(1),)]:
            html = table(*rows).replace("<body>", '<body><div class="mxtgrid" style="display:none">')
            html = html.replace("</body>", "共 1 页</div></body>") + "<html><body></body></html>"
            result = directory_list(html, page_size=20)
            self.assertEqual(result["total"], len(rows))
            self.assertEqual(result["total_pages"], len(rows))
            self.assertNotIn("do-not-copy", str(result))

    def test_current_account_and_organization_order(self):
        worker = RequestOnlyDirectory(HOME, tree(
            {"id": 2, "name": "研发部", "parentId": ACCOUNT, "v3xOrgDepartment": {"other": "internal"}},
            {"id": 3, "name": "财务部", "parentId": ACCOUNT, "v3xOrgDepartment": {}},
            {"id": ACCOUNT, "name": "公司", "parentId": "-1"},
            {"id": "4", "name": "  研发  一组 ", "parentId": 2, "v3xOrgDepartment": {}},
        ))
        result = worker.invoke("organization.tree")
        self.assertEqual(worker.queries, [
            {"method": "home", "addressbookType": "1"},
            {"method": "treeDept", "addressbookType": "1", "accountId": ACCOUNT},
        ])
        self.assertEqual(result["transport"], "central_http_session")
        self.assertEqual(result["organization"], {"account_id": ACCOUNT, "name": "公司"})
        self.assertEqual([row["name"] for row in result["items"]], ["研发部", "研发 一组", "财务部"])
        self.assertEqual([row["has_children"] for row in result["items"]], [True, False, False])
        self.assertEqual(result["items"][1]["parent_department_id"], "2")
        self.assertEqual(result["items"][1]["path"], [])
        self.assertNotIn("internal", str(result))

    def test_group_types_use_registered_home_and_tree_filters(self):
        private = tree({"id": -2, "name": "私人根"}, {"id": -1, "parentId": -2, "name": "未分类"})
        personal = tree({"id": -2, "name": "个人根"})
        system = tree({"id": -1, "name": "系统根"}, {"id": 3, "parentId": -1, "name": "系统组"})
        project = tree({"id": -1, "name": "项目根"}, {"id": 5, "parentId": -1, "name": "项目组"})
        worker = RequestOnlyDirectory(HOME, private, HOME, personal, HOME, system, HOME, project)
        result = worker.invoke("group.list")
        self.assertEqual([row["group_id"] for row in result["items"]], ["-1", "3", "5"])
        self.assertEqual([q["addressbookType"] for q in worker.queries[::2]], ["2", "4", "3", "6"])
        self.assertEqual(worker.queries[1::2], [
            {"method": "treeOwnTeam", "accountId": ACCOUNT, "addressbookType": "2"},
            {"method": "treeOwnTeam", "accountId": ACCOUNT},
            {"method": "treeSysTeam", "accountId": ACCOUNT, "addressbookType": "1", "teamType": "2"},
            {"method": "treeSysTeam", "accountId": ACCOUNT, "addressbookType": "1", "teamType": "3"},
        ])

    def test_duplicate_names_are_resolved_from_a_fresh_exact_member_match(self):
        page = table(member(1), member(2, card=True), total=3,
                     pager="""<a href="javascript:last('memberlist', '2')">末页</a>""")
        worker = RequestOnlyDirectory(HOME, page, HOME, page, HOME, table(member(1)))
        result = worker.invoke("person.search", query="张三", search_type="all", limit=2)
        self.assertEqual(worker.queries[1]["searchContent"], "张三")
        self.assertEqual(worker.queries[1]["searchType"], "all")
        self.assertEqual(result["source_total"], 3)
        self.assertTrue(result["truncated"])
        self.assertEqual(directory_list(page, page_size=2)["total_pages"], 2)
        self.assertEqual(result["items"][1]["mobile_phone"], "******")
        self.assertNotIn("do-not-copy", str(result))
        reference = result["items"][1]["person_ref"]
        detail = worker.invoke("person.get", person_ref=reference)
        self.assertEqual(detail["item"]["person_id"], "2")
        self.assertEqual(worker.queries[3]["searchType"], "name")
        with self.assertRaises(SeeyonAddressbookContractMismatch):
            worker.invoke("person.get", person_ref=reference)

    def test_nonempty_private_search_and_contact_get_use_private_shape(self):
        page = table(member(-12), private=True)
        worker = RequestOnlyDirectory(HOME, page, HOME, page)
        result = worker.invoke("private_contact.search", query="张三", group_id="-1")
        item = result["items"][0]
        self.assertEqual(worker.queries[1]["method"], "listOwnTeamMembers")
        self.assertEqual(item["company"], "研 发 部")
        self.assertEqual(item["job_level"], "工程师")
        self.assertNotIn("department", item)
        self.assertEqual(worker.invoke("private_contact.get", contact_ref=item["contact_ref"])["item"], item)
        self.assertEqual(worker.queries[3]["addressbookType"], "2")
        self.assertEqual(worker.queries[3]["method"], "initList")

    def test_department_group_and_export_reuse_list_rules(self):
        worker = RequestOnlyDirectory(HOME, table(), HOME, table(member(2)), HOME, table(member(2)))
        empty = worker.invoke("department.members", department_id="3", include_descendants=True)
        self.assertEqual(worker.queries[1]["sonDepartmentMembers"], "true")
        self.assertEqual(empty["source_total"], 0)
        self.assertEqual(directory_list(table(), page_size=20)["total_pages"], 0)
        kwargs = {"group_type": "system", "group_id": "3"}
        result = worker.invoke("group.members", **kwargs)
        self.assertEqual(worker.queries[3]["method"], "listSysTeamMembers")
        self.assertEqual(result["items"][0]["person_id"], "2")
        report = worker.invoke("export", source="group_members", **kwargs)
        self.assertEqual(worker.queries[5]["pageSize"], "500")
        self.assertEqual(report["rows"][0]["mobile_phone"], "******")
        self.assertNotIn("person_id", str(report))
        self.assertNotIn("person_ref", str(report))
        with self.assertRaises(ValueError):
            worker.invoke("export", source="group_members", limit=501, **kwargs)

    def test_separate_calls_resolve_the_current_account_and_ignore_hidden_rows(self):
        hidden = member(3).replace("<tr>", "<tr hidden>")
        worker = RequestOnlyDirectory(HOME, table(member(1), hidden, total=1),
                                      HOME.replace(ACCOUNT, "123"), table(member(2)))
        for index, account in enumerate([ACCOUNT, "123"]):
            result = worker.invoke("department.members", department_id="9")
            self.assertEqual([row["person_id"] for row in result["items"]], [str(index + 1)])
            self.assertEqual(worker.queries[2 * index + 1]["accountId"], account)

    def test_ambiguous_or_changed_static_documents_require_the_registered_page(self):
        for home in ("", HOME + '<script>accountId="11"</script>', HOME.replace('value=""', 'value="99"')):
            with self.subTest(home=home), self.assertRaises(OaPageRequired):
                directory_account(home)
        root = {"id": -2, "name": "根"}
        orphan = {"id": 2, "parentId": 33, "name": "未知"}
        for html in (tree(root) * 2, tree(root, root), tree(root, orphan),
                     tree(root, orphan, {"id": 33, "parentId": 2, "name": "循环"})):
            with self.subTest(html=html), self.assertRaises(OaPageRequired):
                directory_tree(html, root_ids={"-2"})
        for html in (table(member(1), member(2)), table(member("invalid")), table(member(1), total=0),
                     table().replace("bTablememberlist", "unknown"), table(total=1)):
            with self.subTest(html=html), self.assertRaises(OaPageRequired):
                directory_list(html, page_size=1)

    def test_auth_denial_and_temporary_errors_are_not_converted_to_empty_or_page_retries(self):
        for status, expected in ((401, SeeyonLoginRequired), (403, SeeyonReadContractMismatch),
                                 (503, SeeyonSessionCheckUnavailable)):
            worker = RequestOnlyDirectory({"status": status})
            with self.subTest(status=status), self.assertRaises(expected):
                worker.invoke("organization.tree")
            self.assertEqual(len(worker.queries), 1)
