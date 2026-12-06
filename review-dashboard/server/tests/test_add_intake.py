"""Single-input routing, without any agent or network service."""

from copy import deepcopy
import io
import json
from pathlib import Path
from datetime import timedelta
from stat import S_IMODE
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from unittest import skipUnless
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter
from support import FORMAT3, Fixture, png, meta, ready
from store import dump, load
from test_readers import CSV, OPTIONS
from test_statements import statement_pdf


class AddIntake(Fixture):
    def setUp(self):
        super().setUp()
        self.currency = json.loads((self.ledger / "ledger.json").read_text())[
            "defaultCurrency"
        ]
        self.bank = "Assets:Bank:Example Current"
        self.meta = meta(
            kind="bank",
            currency=self.currency,
            label="Example Current",
            aliases=["everyday"],
            statement=dict(reader="generic-csv", options=deepcopy(OPTIONS)),
        )
        data = load(self.ledger)[self.ledger / "data/accounts.json"]
        data["accounts"][self.bank] = self.meta
        dump(self.ledger / "data/accounts.json", data)

    def attach(self, client, text, files):
        identity = self.create(client, text, upload=False)
        result = client.post(
            f"/api/drafts/{identity}/files",
            files=[("files", (name, content, media)) for name, content, media in files],
        )
        self.assertEqual(result.status_code, 201, result.text)
        return identity, result.json()["files"]

    def interpretation(self, client, identity, **body):
        response = client.post(f"/api/drafts/{identity}/interpret", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_words_and_alias_plus_month_are_server_owned(self):
        with self.client(worker=False) as client:
            for text in (
                "bank statement for October",
                "card statement",
                "Read everyday statement for October",
            ):
                response = client.post("/api/add/interpret", json=dict(text=text))
                self.assertEqual(response.json()["kind"], "statement", text)
            for text in (
                "everyday October",
                "everyday doctor 12",
                "everyday fee may be waived",
                "everyday lunch 12",
            ):
                self.assertEqual(
                    client.post("/api/add/interpret", json=dict(text=text)).json()[
                        "kind"
                    ],
                    "expense",
                    text,
                )
            for text in (
                "Card statement of charges",
                "Bank statement printing fee 50",
                "Statement fee 50",
            ):
                self.assertEqual(
                    client.post("/api/add/interpret", json=dict(text=text)).json()[
                        "kind"
                    ],
                    "ambiguous",
                    text,
                )

    def test_word_interpretation_reads_atomic_documents_during_a_writer(self):
        from transactions import ledger_lock as real_lock

        with (
            self.client(worker=False) as client,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with (
                real_lock(self.ledger),
                patch(
                    "add_intake.load",
                    side_effect=ValueError(
                        "Temporary rule link during a multi-document write"
                    ),
                ),
            ):
                response = pool.submit(
                    client.post,
                    "/api/add/interpret",
                    json=dict(text="read everyday statement for October"),
                ).result(5)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["kind"], "statement")

    def test_statement_attachment_uses_accounts_with_a_cold_cache_during_a_writer(self):
        from ledger_lock import ledger_lock

        with self.client(worker=False) as client, ThreadPoolExecutor(1) as pool:
            identity, _ = self.attach(
                client,
                "Read everyday statement for October",
                [
                    (
                        "Document.pdf",
                        statement_pdf("Fictional export"),
                        "application/pdf",
                    )
                ],
            )
            with ledger_lock(self.ledger):
                preview = pool.submit(self.interpretation, client, identity).result(5)
            self.assertEqual(preview["files"][0]["kind"], "statement")
            self.assertEqual(preview["files"][0]["account"], self.bank)

    def test_csv_recognition_and_continue_are_separate_and_idempotent(self):
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client,
                "everyday January",
                [("Export.csv", CSV, "text/csv")],
            )
            preview = self.interpretation(client, identity)["files"][0]
            self.assertEqual(preview["kind"], "statement")
            self.assertTrue(preview["builtin"])
            self.assertEqual(preview["account"], self.bank)
            self.assertEqual(preview["currency"], self.currency)
            self.assertEqual(client.get("/api/statements").json()["sessions"], [])
            result = client.post(f"/api/drafts/{identity}/continue", json={})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(len(result.json()["statements"]), 1)
            self.assertEqual(result.json()["drafts"], [])
            self.assertEqual(
                client.post(f"/api/drafts/{identity}/continue", json={}).json(),
                result.json(),
            )
            self.assertEqual(client.get("/api/drafts").json(), [])
            self.assertEqual(len(client.get("/api/statements").json()["sessions"]), 1)
            self.assertEqual(self.calls(), [])
            self.assertEqual(
                client.patch(
                    f"/api/drafts/{identity}", json=dict(text="late edit")
                ).status_code,
                409,
            )

    def test_workbook_extensions_use_registry_and_retain_mapping(self):
        import openpyxl, xlwt

        data = load(self.ledger)[self.ledger / "data/accounts.json"]
        data["accounts"][self.bank]["statement"]["reader"] = "generic-sheet"
        dump(self.ledger / "data/accounts.json", data)
        for extension in ("xlsx", "xls"):
            if extension == "xlsx":
                workbook = openpyxl.Workbook()
                sheet = workbook.active
                for row in CSV.decode().splitlines():
                    sheet.append(row.split(","))
                output = io.BytesIO()
                workbook.save(output)
            else:
                workbook = xlwt.Workbook()
                sheet = workbook.add_sheet("Sheet")
                for i, row in enumerate(CSV.decode().splitlines()):
                    for j, value in enumerate(row.split(",")):
                        sheet.write(i, j, value)
                output = io.BytesIO()
                workbook.save(output)
            with self.client(worker=False) as client:
                identity, _ = self.attach(
                    client,
                    "everyday January",
                    [
                        (
                            f"Export.{extension}",
                            output.getvalue(),
                            "application/octet-stream",
                        )
                    ],
                )
                preview = self.interpretation(client, identity)["files"][0]
                self.assertEqual(preview["reader"], "generic-sheet")
                self.assertEqual(preview["account"], self.bank)

    def test_tabular_files_cannot_be_routed_to_the_expense_agent(self):
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client, "everyday January", [("Export.csv", CSV, "text/csv")]
            )
            fid = files[0]["id"]
            self.assertFalse(
                self.interpretation(client, identity)["files"][0]["can_choose_kind"]
            )
            response = client.post(
                f"/api/drafts/{identity}/continue",
                json=dict(choices={fid: dict(kind="receipt")}),
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                client.get(f"/api/drafts/{identity}").json()["state"], "editing"
            )
            self.assertEqual(self.calls(), [])

    def test_csv_encoding_is_owned_by_the_configured_reader(self):
        data = load(self.ledger)[self.ledger / "data/accounts.json"]
        data["accounts"][self.bank]["statement"]["options"]["encoding"] = "cp1252"
        dump(self.ledger / "data/accounts.json", data)
        content = CSV.decode().replace("Fable Shop", "Fable Café").encode("cp1252")
        with self.client(worker=False) as client:
            identity, _ = self.attach(
                client, "everyday January", [("Encoded.csv", content, "text/csv")]
            )
            preview = self.interpretation(client, identity)["files"][0]
            self.assertEqual(preview["account"], self.bank)
            self.assertEqual(preview["start"], "2026-01-01")

    def test_pdf_decision_table_and_explicit_choices(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        out = io.BytesIO()
        writer.write(out)
        with self.client(worker=False) as client:
            pdf = ("Document.pdf", out.getvalue(), "application/pdf")
            recognised = (pdf[0], statement_pdf(), pdf[2])
            image = ("Receipt.png", png(), "image/png")
            for text, uploads, expected in (
                ("", [pdf], "receipt"),
                ("Lunch 12", [pdf], "receipt"),
                ("Lunch 12 from everyday on 2 October", [pdf], "receipt"),
                ("everyday October", [pdf], "receipt"),
                ("Everyday doctor visit 12", [pdf], "receipt"),
                ("Everyday annual fee may be waived 500", [pdf], "receipt"),
                ("Hotel statement of charges 4200", [pdf], "ambiguous"),
                ("Bank statement printing fee 50", [pdf], "ambiguous"),
                ("Card statement of charges", [pdf], "ambiguous"),
                ("Statement fee 50", [pdf], "ambiguous"),
                ("October STATEMENT", [pdf], "ambiguous"),
                ("card statement", [pdf], "statement"),
                ("Read my card statement", [pdf], "statement"),
                ("October statement", [pdf, image], "ambiguous"),
                ("Read my card statement", [image, pdf], "ambiguous"),
                ("Lunch 12", [image, pdf], "receipt"),
                ("", [recognised], "statement"),
                ("Lunch 12", [image, recognised], "statement"),
            ):
                with self.subTest(text=text, files=len(uploads)):
                    draft_id, _ = self.attach(client, text, uploads)
                    results = self.interpretation(client, draft_id)["files"]
                    for result in results:
                        is_pdf = result["name"] == pdf[0]
                        self.assertEqual(result["can_choose_kind"], is_pdf)
                        self.assertEqual(
                            result["kind"], expected if is_pdf else "receipt"
                        )
                        self.assertEqual(
                            bool(result.get("explicit_choice_required")),
                            is_pdf
                            and text == "Read my card statement"
                            and len(uploads) == 2,
                        )

            identity, files = self.attach(client, "October statement", [pdf])
            fid = files[0]["id"]
            self.assertTrue(
                client.post(f"/api/drafts/{identity}/continue", json={}).json()[
                    "blocked"
                ]
            )
            for kind in ("statement", "receipt"):
                self.assertEqual(
                    self.interpretation(
                        client, identity, choices={fid: dict(kind=kind)}
                    )["files"][0]["kind"],
                    kind,
                )
            for text in ("October statement", "Lunch 12 cash"):
                statement, files = self.attach(client, text, [pdf])
                choice = {files[0]["id"]: dict(kind="statement")}
                result = client.post(
                    f"/api/drafts/{statement}/continue", json=dict(choices=choice)
                )
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(len(result.json()["statements"]), 1)
                if text == "October statement":
                    self.assertEqual(result.json()["drafts"], [])
                else:
                    [expense] = result.json()["drafts"]
                    self.assertEqual(expense["text"], text)
                    self.assertEqual(expense["files"], [])
            receipt, files = self.attach(client, "Lunch 12", [pdf, image])
            self.assertEqual(
                self.interpretation(
                    client, receipt, choices={files[0]["id"]: dict(kind="statement")}
                )["files"][0]["kind"],
                "statement",
            )
            continued = client.post(f"/api/drafts/{receipt}/continue", json={})
            self.assertEqual(continued.status_code, 200, continued.text)
            self.assertEqual(continued.json()["statements"], [])
            self.assertEqual(len(continued.json()["drafts"][0]["files"]), 2)

    def test_usual_and_bill_validate_settled_file_kinds_and_replay_them(self):
        from test_rules import payment_rule

        fixed = payment_rule()
        varying = dict(
            fixed, id="f000000000000002", amount="varies", description="Pine club"
        )
        dump(self.ledger / "data/forecast.json", [fixed, varying])
        self.checkpoint("Fictional rules")
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        out = io.BytesIO()
        writer.write(out)
        with self.client(worker=False) as client:
            for route, rule in (("usual", fixed), ("bill", varying)):
                with self.subTest(route=route):
                    identity, files = self.attach(
                        client,
                        "Read my card statement",
                        [("Document.pdf", out.getvalue(), "application/pdf")],
                    )
                    fid = files[0]["id"]
                    draft_path = f"/api/drafts/{identity}"
                    path = f"{draft_path}/{route}"
                    body = dict(
                        **self.rule_card(client, rule["id"]),
                        date=rule["date"],
                        amount="100.00",
                        file_kinds={fid: "receipt"},
                    )
                    self.assertEqual(client.post(path, json=body).status_code, 409)
                    choices = {fid: dict(kind="receipt")}
                    self.assertEqual(
                        client.patch(
                            draft_path, json=dict(file_choices=choices)
                        ).status_code,
                        200,
                    )
                    self.assertEqual(
                        client.get(draft_path).json()["file_choices"], choices
                    )
                    self.assertEqual(
                        self.interpretation(client, identity)["files"][0]["kind"],
                        "receipt",
                    )
                    omitted = {k: v for k, v in body.items() if k != "file_kinds"}
                    self.assertEqual(client.post(path, json=omitted).status_code, 409)
                    forged = dict(body, file_kinds={fid: "statement"})
                    self.assertEqual(client.post(path, json=forged).status_code, 409)
                    result = client.post(path, json=body)
                    self.assertEqual(result.status_code, 200, result.text)
                    with patch(
                        "add_intake.interpret",
                        side_effect=AssertionError("Reinterpreted replay"),
                    ):
                        self.assertEqual(client.post(path, json=body).status_code, 200)
                        self.assertEqual(
                            client.post(path, json=forged).status_code, 409
                        )

    def seed_fast_rules(self):
        from test_rules import payment_rule

        fixed = payment_rule()
        varying = dict(fixed, id="f000000000000002", amount="varies")
        dump(self.ledger / "data/forecast.json", [fixed, varying])
        self.checkpoint("Fictional rules")
        return (("usual", fixed), ("bill", varying))

    def accept_payment(self, client, route, rule, receipt):
        identity, [file] = self.attach(client, "Lunch 12", [receipt])
        url = f"/api/drafts/{identity}"
        body = dict(
            **self.rule_card(client, rule["id"]),
            date=rule["date"],
            amount="100.00",
            file_kinds={file["id"]: "receipt"},
        )
        accepted = client.post(f"{url}/{route}", json=body)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        return identity, file

    def test_usual_files_evidence_and_advances_the_rule_in_one_save(self):
        (_, rule), _ = self.seed_fast_rules()
        receipt = png()
        with self.client() as client:
            identity, _ = self.accept_payment(
                client, "usual", rule, ("Receipt.png", receipt, "image/png")
            )
            saved = self.wait(client, identity, "added")
            result = saved["result"]
            self.assertEqual(self.head(), result["commit_id"])
            [filed] = result["sources"]
            self.assertTrue((self.ledger / filed).is_file())
            documents = load(self.view)
            [entry] = documents[self.view / "data/expenses/2026.json"]
            self.assertEqual(entry["rule"]["id"], rule["id"])
            [advanced] = [
                r
                for r in documents[self.view / "data/forecast.json"]
                if r["id"] == rule["id"]
            ]
            self.assertGreater(advanced["date"], rule["date"])

    def test_legacy_payments_retry_and_pick_up_but_refuse_statement_evidence(self):
        routes = self.seed_fast_rules()
        receipt = (
            "Receipt.pdf",
            statement_pdf("Fictional lunch receipt"),
            "application/pdf",
        )
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            for route, rule in routes:
                with self.subTest(route=route):
                    identity, _ = self.accept_payment(client, route, rule, receipt)
                    draft = drafts.get(identity)
                    draft.pop("payment_attachments")
                    draft.update(state="failed")
                    drafts.put(draft)
                    result = client.post(f"/api/drafts/{identity}/retry")
                    self.assertEqual(result.status_code, 200, result.text)
                    client.app.state.worker.process(drafts.get(identity))
                    [source] = drafts.get(identity)["result"]["sources"]
                    self.assertEqual((self.ledger / source).read_bytes(), receipt[1])
                    for password in (None, "fictional-secret"):
                        identity, [file] = self.attach(
                            client,
                            "Lunch 12",
                            [
                                (
                                    "Card.pdf",
                                    statement_pdf(password=password),
                                    "application/pdf",
                                )
                            ],
                        )
                        legacy = drafts.get(identity)
                        legacy.update(
                            state="queued",
                            **{
                                "usual_payment"
                                if route == "usual"
                                else "bill_request": {"legacy": True},
                            },
                        )
                        with self.assertRaisesRegex(
                            ValueError, "locked PDF|whether it is a statement"
                        ):
                            client.app.state.worker.process(legacy)

    def test_payment_rejects_replacement_between_pickup_and_pin_and_during_filing(self):
        from transactions import Transaction
        from shutil import copyfile

        routes = self.seed_fast_rules()
        receipt = (
            "Receipt.pdf",
            statement_pdf("Fictional lunch receipt"),
            "application/pdf",
        )
        replacement = statement_pdf()
        original_pin = Transaction.pin_uploads
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            for route, rule in routes:
                identity, file = self.accept_payment(client, route, rule, receipt)
                source = drafts.folder(identity) / "files" / file["name"]
                before = self.bytes()

                def swap_before_pin(tx, paths, source=source):
                    source.write_bytes(replacement)
                    original_pin(tx, paths)

                def swap_during_copy(upload, target, source=source):
                    if upload == source:
                        source.write_bytes(replacement)
                    return copyfile(upload, target)

                for target, swap in (
                    ("transactions.Transaction.pin_uploads", swap_before_pin),
                    ("transactions.shutil.copyfile", swap_during_copy),
                ):
                    with self.subTest(route=route, target=target):
                        source.write_bytes(receipt[1])
                        with patch(target, autospec=True, side_effect=swap):
                            with self.assertRaisesRegex(
                                ValueError, "attachments changed"
                            ):
                                client.app.state.worker.process(drafts.get(identity))
                        self.assertEqual(self.bytes(), before)
                        self.assertEqual(source.read_bytes(), replacement)

    def test_payment_acceptance_hashes_the_bytes_seen_by_the_reader(self):
        from hashlib import sha256
        from statement_readers import Reader

        routes = self.seed_fast_rules()
        original = statement_pdf("Fictional lunch receipt")
        replacement = statement_pdf()
        recognise = Reader.recognise
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            for route, rule in routes:
                with self.subTest(route=route):
                    identity, [file] = self.attach(
                        client,
                        "Lunch 12",
                        [("Receipt.pdf", original, "application/pdf")],
                    )
                    source = drafts.folder(identity) / "files" / file["name"]

                    def replace_after_recognition(reader, path, source=source):
                        result = recognise(reader, path)
                        source.write_bytes(replacement)
                        return result

                    with patch.object(Reader, "recognise", replace_after_recognition):
                        accepted = client.post(
                            f"/api/drafts/{identity}/{route}",
                            json=dict(
                                **self.rule_card(client, rule["id"]),
                                date=rule["date"],
                                amount="100.00",
                                file_kinds={file["id"]: "receipt"},
                            ),
                        )
                    self.assertEqual(accepted.status_code, 200, accepted.text)
                    draft = drafts.get(identity)
                    self.assertEqual(
                        draft["payment_attachments"],
                        {file["id"]: sha256(original).hexdigest()},
                    )
                    with self.assertRaisesRegex(ValueError, "attachments changed"):
                        client.app.state.worker.process(draft)

    def test_accepted_payment_rejects_a_replacement_at_pickup_and_retry(self):
        from test_rules import payment_rule

        fixed = payment_rule()
        varying = dict(fixed, id="f000000000000002", amount="varies")
        dump(self.ledger / "data/forecast.json", [fixed, varying])
        self.checkpoint("Fictional rules")
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            worker = client.app.state.worker
            for route, rule in (("usual", fixed), ("bill", varying)):
                with self.subTest(route=route):
                    identity, [receipt] = self.attach(
                        client, "Lunch 12", [("Receipt.png", png(), "image/png")]
                    )
                    path = f"/api/drafts/{identity}"
                    body = dict(
                        **self.rule_card(client, rule["id"]),
                        date=rule["date"],
                        amount="100.00",
                        file_kinds={receipt["id"]: "receipt"},
                    )
                    accepted = client.post(f"{path}/{route}", json=body)
                    self.assertEqual(accepted.status_code, 200, accepted.text)
                    if route == "usual":
                        claim = client.post(f"{path}/claim", json={})
                        self.assertEqual(claim.status_code, 200, claim.text)
                        token = claim.json()["claim_token"]
                        removed = client.delete(
                            f"{path}/files/{receipt['id']}",
                            params=dict(claim_token=token),
                        )
                        self.assertEqual(removed.status_code, 200, removed.text)
                        swapped = client.post(
                            f"{path}/files",
                            data=dict(claim_token=token),
                            files=[
                                (
                                    "files",
                                    ("Card.pdf", statement_pdf(), "application/pdf"),
                                )
                            ],
                        )
                        self.assertEqual(swapped.status_code, 201, swapped.text)
                        released = client.post(
                            f"{path}/release", json=dict(claim_token=token)
                        )
                        self.assertEqual(released.status_code, 200, released.text)
                    else:
                        # A bill cannot be claimed by the form. Simulate changed bytes
                        # with the same ID, as when the stored attachment is replaced.
                        (
                            drafts.folder(identity) / "files" / receipt["name"]
                        ).write_bytes(statement_pdf())
                    draft = drafts.get(identity)
                    with self.assertRaisesRegex(ValueError, "attachments changed"):
                        worker.process(draft)
                    draft.update(state="failed")
                    drafts.put(draft)
                    for action in (route, "retry"):
                        result = client.post(f"{path}/{action}", json=body)
                        self.assertEqual(result.status_code, 409, result.text)
                        self.assertIn("attachments changed", result.json()["detail"])

    def test_fast_payments_refuse_recognised_statements_even_as_receipts(self):
        from test_rules import payment_rule

        fixed = payment_rule()
        varying = dict(
            fixed, id="f000000000000002", amount="varies", description="Pine club"
        )
        dump(self.ledger / "data/forecast.json", [fixed, varying])
        self.checkpoint("Fictional rules")
        with self.client() as client:
            for route, rule in (("usual", fixed), ("bill", varying)):
                for password in (None, "fictional-secret"):
                    with self.subTest(route=route, locked=bool(password)):
                        identity, [file] = self.attach(
                            client,
                            "Lunch 12",
                            [
                                (
                                    "Card.pdf",
                                    statement_pdf(
                                        "Fictional lunch receipt", password=password
                                    )
                                    if password
                                    else statement_pdf(),
                                    "application/pdf",
                                )
                            ],
                        )
                        fid = file["id"]
                        path = f"/api/drafts/{identity}"
                        choice = client.patch(
                            path, json=dict(file_choices={fid: dict(kind="receipt")})
                        )
                        self.assertEqual(choice.status_code, 200, choice.text)
                        result = client.post(
                            f"{path}/{route}",
                            json=dict(
                                **self.rule_card(client, rule["id"]),
                                date=rule["date"],
                                amount="100.00",
                                file_kinds={fid: "receipt"},
                            ),
                        )
                        self.assertEqual(result.status_code, 409, result.text)
                        if password:
                            detail = result.json()["detail"]
                            self.assertIn("usual payment shortcut", detail)
                            self.assertIn("Continue and enter its password", detail)

    def test_locked_receipt_reaches_agent_and_files_only_encrypted_original(self):
        self.checkpoint("Fictional accounts")
        self.set_answers(ready(new=False))
        original = statement_pdf("Fictional lunch receipt", password="fictional-secret")
        with self.client() as client:
            identity, [file] = self.attach(
                client, "Lunch 12", [("Locked.pdf", original, "application/pdf")]
            )
            path = f"/api/drafts/{identity}"
            continued = client.post(
                f"{path}/continue",
                json=dict(passwords={file["id"]: "fictional-secret"}),
            )
            self.assertEqual(continued.status_code, 200, continued.text)
            saved = self.wait(client, identity, "added")
            self.assertEqual(len(self.calls()), 1)
            self.assertIn("Fictional lunch receipt", self.calls()[0]["stdin"])
            if self.format3_files is not None:
                self.assertTrue(
                    any("/.format3/exports/" in arg for arg in self.calls()[0]["argv"])
                )
            [source] = saved["result"]["sources"]
            self.assertEqual((self.ledger / source).read_bytes(), original)
            self.assertFalse(client.app.state.drafts.unlocked_folder(saved).exists())

    def test_unlocks_expire_and_retry_requests_password_then_cleans_handover(self):
        original = statement_pdf("Fictional lunch receipt", password="fictional-secret")
        with self.client(worker=False) as client:
            identity, [file] = self.attach(
                client, "Lunch 12", [("Locked.pdf", original, "application/pdf")]
            )
            path = f"/api/drafts/{identity}"
            unlock = dict(passwords={file["id"]: "fictional-secret"})
            self.assertEqual(
                client.post(f"{path}/continue", json=unlock).status_code, 200
            )
            drafts = client.app.state.drafts
            draft = drafts.get(identity)
            copy = drafts.unlocked_folder(draft) / file["name"]
            draft["state"] = "failed"
            drafts.put(draft)
            drafts.purge(at=drafts.clock() + timedelta(hours=2))
            self.assertFalse(copy.exists())
            self.assertEqual(
                client.get(path).json()["receipt_passwords_needed"], [file["id"]]
            )
            result = client.post(f"{path}/retry")
            self.assertEqual(result.status_code, 409, result.text)
            detail = result.json()["detail"]
            self.assertEqual(detail["kind"], "receipt_passwords_needed")
            self.assertEqual(detail["file_ids"], [file["id"]])
            self.assertIn("Enter the password again", detail["message"])
            result = client.post(f"{path}/retry", json=unlock)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertTrue(copy.exists())
            answer = dict(
                ready(new=False),
                status="not_expense",
                entry=None,
                explanation="This is a statement.",
            )
            self.set_answers(answer)
            client.app.state.worker.process(drafts.get(identity))
            saved = client.get(path).json()
            self.assertEqual(saved["statement_file"], file["id"])
            self.assertFalse(copy.exists())
            self.assertEqual(
                (drafts.folder(identity) / "files" / file["name"]).read_bytes(),
                original,
            )

    def test_partial_unlock_retry_keeps_older_copies_and_hand_retry_uses_originals(
        self,
    ):
        self.checkpoint("Fictional accounts")
        password = "fictional-secret"
        original = statement_pdf("Fictional lunch receipt", password=password)
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client,
                "Lunch 12",
                [(f"Receipt {n}.pdf", original, "application/pdf") for n in range(3)],
            )
            url = f"/api/drafts/{identity}"
            all_passwords = {file["id"]: password for file in files}
            self.assertEqual(
                client.post(
                    f"{url}/continue", json=dict(passwords=all_passwords)
                ).status_code,
                200,
            )
            drafts = client.app.state.drafts
            queued = drafts.get(identity)
            copies = [drafts.unlocked_folder(queued) / file["name"] for file in files]
            kept, first, second = copies
            first.unlink()
            second.unlink()
            queued.update(state="failed")
            drafts.put(queued)
            body = dict(passwords={files[1]["id"]: password, files[2]["id"]: "wrong"})
            refused = client.post(f"{url}/retry", json=body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                refused.json()["detail"]["file_ids"], [f["id"] for f in files[1:]]
            )
            self.assertTrue(kept.exists())
            self.assertFalse(first.exists())
            self.assertFalse(second.exists())

            claim = client.post(f"{url}/claim", json={})
            self.assertEqual(claim.status_code, 200, claim.text)
            token = claim.json()["claim_token"]
            form = dict(
                ready(new=False), **{"attachment-names": ["One", "Two", "Three"]}
            )
            checked = client.post(
                f"{url}/hand-form", json=dict(claim_token=token, proposal=form)
            )
            self.assertTrue(checked.json()["ok"], checked.text)
            hand = client.post(
                f"{url}/hand-add",
                json=dict(
                    claim_token=token,
                    proposal_hash=checked.json()["proposal_hash"],
                    approved_accounts=[],
                ),
            )
            self.assertEqual(hand.status_code, 200, hand.text)
            failed = drafts.get(identity)
            failed.update(state="failed")
            drafts.put(failed)
            drafts.purge(at=drafts.clock() + timedelta(hours=2))
            self.assertFalse(kept.exists())
            self.assertFalse(client.get(url).json().get("receipt_passwords_needed"))
            retried = client.post(f"{url}/retry")
            self.assertEqual(retried.status_code, 200, retried.text)
            client.app.state.worker.process(drafts.get(identity))
            sources = drafts.get(identity)["result"]["sources"]
            self.assertEqual(
                [(self.ledger / path).read_bytes() for path in sources], [original] * 3
            )
            self.assertEqual(self.calls(), [])

    def test_unlocks_are_private_and_removed_when_dispatch_or_attachment_is_abandoned(
        self,
    ):
        self.checkpoint("Fictional accounts")
        original = statement_pdf("Fictional lunch receipt", password="fictional-secret")
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            for action in ("discard", "remove", "dispatch failure"):
                with self.subTest(action=action):
                    identity, [file] = self.attach(
                        client,
                        "Lunch 12",
                        [("Locked.pdf", original, "application/pdf")],
                    )
                    path = f"/api/drafts/{identity}"
                    unlock = dict(passwords={file["id"]: "fictional-secret"})
                    draft = drafts.get(identity)
                    copy = drafts.unlocked_folder(draft) / file["name"]
                    if action == "dispatch failure":
                        with patch.object(
                            drafts, "save_time", side_effect=ValueError("abandoned")
                        ):
                            result = client.post(f"{path}/continue", json=unlock)
                        self.assertEqual(result.status_code, 409, result.text)
                    else:
                        result = client.post(f"{path}/continue", json=unlock)
                        self.assertEqual(result.status_code, 200, result.text)
                        self.assertEqual(S_IMODE(copy.parent.stat().st_mode), 0o700)
                        self.assertEqual(S_IMODE(copy.stat().st_mode), 0o600)
                        if action == "discard":
                            result = client.delete(path)
                            self.assertIn(result.status_code, (200, 204), result.text)
                        else:
                            claim = client.post(f"{path}/claim", json={})
                            self.assertEqual(claim.status_code, 200, claim.text)
                            result = client.delete(
                                f"{path}/files/{file['id']}",
                                params=dict(claim_token=claim.json()["claim_token"]),
                            )
                            self.assertEqual(result.status_code, 200, result.text)
                    self.assertFalse(copy.exists())
                    if action != "remove":
                        self.assertEqual(
                            (copy.parent.parent / file["name"]).read_bytes(), original
                        )

    def test_passwords_are_not_retained_or_echoed(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.encrypt("fictional-secret")
        out = io.BytesIO()
        writer.write(out)
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client,
                "card statement",
                [("Locked.pdf", out.getvalue(), "application/pdf")],
            )
            fid = files[0]["id"]
            self.assertTrue(self.interpretation(client, identity)["files"][0]["locked"])
            receipt, receipt_files = self.attach(
                client, "", [("Locked.pdf", out.getvalue(), "application/pdf")]
            )
            receipt_id = receipt_files[0]["id"]
            choice = {receipt_id: dict(kind="receipt")}
            preview = self.interpretation(client, receipt, choices=choice)["files"][0]
            self.assertTrue(preview["locked"])
            self.assertEqual(preview["kind"], "receipt")
            unlocked = client.post(
                f"/api/drafts/{receipt}/continue",
                json=dict(choices=choice, passwords={receipt_id: "fictional-secret"}),
            )
            self.assertEqual(unlocked.status_code, 200, unlocked.text)
            uploads = client.app.state.drafts.folder(receipt) / "files"
            name = receipt_files[0]["name"]
            self.assertTrue(PdfReader(uploads / name).is_encrypted)
            self.assertFalse(PdfReader(uploads / "unlocked" / name).is_encrypted)
            bad = self.interpretation(client, identity, passwords={fid: "incorrect"})[
                "files"
            ][0]
            self.assertEqual(
                bad["error"], "That password didn't open the file. Try again."
            )
            good = self.interpretation(
                client, identity, passwords={fid: "fictional-secret"}
            )["files"][0]
            self.assertFalse(good["locked"])
            result = client.post(
                f"/api/drafts/{identity}/continue",
                json=dict(passwords={fid: "fictional-secret"}),
            ).json()
            session = result["statements"][0]
            self.assertEqual(session["state"], "reading")
            for path in (self.ledger / "drafts").rglob("*.json"):
                self.assertNotIn("fictional-secret", path.read_text())
                self.assertNotIn("incorrect", path.read_text())
            self.assertTrue(
                client.app.state.statements.folder(session["id"])
                .joinpath("original.pdf")
                .is_file()
            )

    def test_several_statements_plus_receipt_dispatch_separately_and_failure_is_local(
        self,
    ):
        with self.client(worker=False) as client:
            identity, _ = self.attach(
                client,
                "lunch 12",
                [
                    ("One.csv", CSV, "text/csv"),
                    ("Bad.csv", b"Unmapped\nwrong\n", "text/csv"),
                    ("Receipt.png", png(), "image/png"),
                ],
            )
            result = client.post(f"/api/drafts/{identity}/continue", json={}).json()
            self.assertEqual(len(result["statements"]), 2)
            self.assertEqual(len(result["drafts"]), 1)
            draft = result["drafts"][0]
            self.assertEqual(draft["text"], "lunch 12")
            self.assertEqual(len(draft["files"]), 1)
            sessions = client.app.state.statements
            for session in result["statements"]:
                import threading

                sessions.work(threading.Event())
            bad = next(
                sessions.get(s["id"])
                for s in result["statements"]
                if s["original_name"] == "Bad.csv"
            )
            good = next(
                sessions.get(s["id"])
                for s in result["statements"]
                if s["original_name"] == "One.csv"
            )
            self.assertEqual(bad["state"], "couldnt_read")
            self.assertEqual(good["state"], "found")
            self.assertEqual(self.calls(), [])

    def test_currency_mismatch_is_blocked_and_account_creation_is_only_staged(self):
        other = next(
            c
            for c in load(self.ledger)[self.ledger / "data/accounts.json"][
                "commodities"
            ]
            if c != self.currency
        )
        data = load(self.ledger)[self.ledger / "data/accounts.json"]
        data["accounts"][self.bank]["statement"]["options"]["currency"] = other
        dump(self.ledger / "data/accounts.json", data)
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client, "everyday January", [("Other.csv", CSV, "text/csv")]
            )
            fid = files[0]["id"]
            before = (self.view / "data/accounts.json").read_bytes()
            preview = self.interpretation(client, identity)["files"][0]
            self.assertTrue(preview["mismatch"])
            self.assertTrue(
                client.post(f"/api/drafts/{identity}/continue", json={}).json()[
                    "blocked"
                ]
            )
            staged = self.interpretation(
                client,
                identity,
                choices={fid: dict(new_account=dict(name="New Current", kind="bank"))},
            )["files"][0]
            self.assertFalse(staged["mismatch"])
            self.assertEqual(staged["new_account"]["currency"], other)
            self.assertEqual(before, (self.view / "data/accounts.json").read_bytes())

    def test_trash_and_continue_with_a_new_account_never_invert_locks(self):
        from currency_settings import create_account
        from ledger_lock import ledger_lock

        self.checkpoint("Declare fictional account")
        creating, trash_locked = threading.Event(), threading.Event()
        results = {}

        @contextmanager
        def bounded_lock(root):
            deadline = time.monotonic() + 3
            while True:
                try:
                    with ledger_lock(root, blocking=False) as fd:
                        yield fd
                    return
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AssertionError(
                            "Continue waited for Trash while holding drafts.mutex"
                        )
                    time.sleep(0.01)

        def create(*args, **options):
            creating.set()
            self.assertTrue(trash_locked.wait(5))
            return create_account(*args, **options)

        with self.client(worker=False) as client:
            identity, files = self.attach(
                client, "everyday January", [("New.csv", CSV, "text/csv")]
            )
            choices = {
                files[0]["id"]: dict(new_account=dict(kind="bank", name="New Current"))
            }
            retention = client.app.state.retention
            listing = retention.listing

            def trash(**kwargs):
                with ledger_lock(self.ledger):
                    trash_locked.set()
                    return listing(**kwargs)

            def request(key, path, **kwargs):
                try:
                    results[key] = getattr(client, "post" if kwargs else "get")(
                        path, **kwargs
                    )
                except Exception as exc:
                    results[key] = exc

            with (
                patch("currency_settings.create_account", create),
                patch("currency_settings.ledger_lock", bounded_lock),
                patch.object(retention, "listing", trash),
            ):
                first = threading.Thread(
                    target=request,
                    args=("continue", f"/api/drafts/{identity}/continue"),
                    kwargs={"json": dict(choices=choices)},
                    daemon=True,
                )
                first.start()
                self.assertTrue(creating.wait(5))
                second = threading.Thread(
                    target=request, args=("trash", "/api/trash"), daemon=True
                )
                second.start()
                first.join(15)
                second.join(15)
                self.assertFalse(
                    first.is_alive() or second.is_alive(),
                    "Trash and Continue deadlocked",
                )
            self.assertEqual(
                getattr(results["continue"], "status_code", None), 200, results
            )
            self.assertEqual(results["trash"].status_code, 200)
            again = client.post(
                f"/api/drafts/{identity}/continue", json=dict(choices=choices)
            )
            self.assertEqual(again.json(), results["continue"].json())

    def test_continue_revalidates_after_account_creation_and_reuses_the_stage_on_retry(
        self,
    ):
        from currency_settings import create_account

        self.checkpoint("Declare fictional account")
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            for changed in ("text", "discarded", "discard_requested"):
                with self.subTest(changed=changed):
                    identity, files = self.attach(
                        client,
                        "everyday January",
                        [(f"{changed}.csv", CSV, "text/csv")],
                    )
                    fid = files[0]["id"]
                    choices = {
                        fid: dict(new_account=dict(kind="bank", name="New " + changed))
                    }

                    def create(*args, **options):
                        result = create_account(*args, **options)
                        with drafts.mutex:
                            latest = drafts.get(identity)
                            if changed == "text":
                                latest["text"] = "Edited while preparing the account"
                            elif changed == "discarded":
                                latest["trashed_at"] = "2026-11-01T00:00:00+00:00"
                            else:
                                latest["discard_requested"] = True
                            drafts.put(latest)
                        return result

                    with patch(
                        "currency_settings.create_account", side_effect=create
                    ) as created:
                        refused = client.post(
                            f"/api/drafts/{identity}/continue",
                            json=dict(choices=choices),
                        )
                        self.assertIn(refused.status_code, (404, 409), refused.text)
                        self.assertEqual(created.call_count, 1)
                    latest = drafts.get(identity, include_discarded=True)
                    self.assertIn(fid, latest["intake_accounts"])
                    self.assertFalse(
                        any(
                            s.get("intake_draft") == identity
                            for s in client.get("/api/statements").json()["sessions"]
                        )
                    )
                    latest.pop("trashed_at", None)
                    latest.pop("discard_requested", None)
                    drafts.put(latest)
                    with patch(
                        "currency_settings.create_account",
                        side_effect=AssertionError("Account was created twice"),
                    ):
                        retried = client.post(
                            f"/api/drafts/{identity}/continue",
                            json=dict(choices=choices),
                        )
                    self.assertEqual(retried.status_code, 200, retried.text)
                    for session in retried.json()["statements"]:
                        client.app.state.statements.discard(session["id"])

    @skipUnless(FORMAT3, "requires format 3's account receipt")
    def test_format3_continue_finds_its_created_account_after_a_stop(self):
        from currency_settings import create_account

        class Stop(Exception):
            """A stop after the account's receipt, before the draft records it."""

        def create(*args, **options):
            create_account(*args, **options)
            raise Stop

        self.checkpoint("Declare fictional account")
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client, "everyday January", [("New.csv", CSV, "text/csv")]
            )
            fid = files[0]["id"]
            body = dict(
                choices={fid: dict(new_account=dict(kind="bank", name="New Current"))}
            )
            path = f"/api/drafts/{identity}/continue"
            refresh = client.app.state.data_refresh
            with (
                patch("currency_settings.create_account", create),
                patch.object(refresh, "request", wraps=refresh.request) as request,
            ):
                stopped = client.post(path, json=body)
            self.assertEqual(stopped.status_code, 409, stopped.text)
            revision = self.head()
            request.assert_called_once_with(revision)
            pending = client.app.state.drafts.get(identity)
            self.assertIn(fid, pending["intake_account_pending"])
            self.assertNotIn(fid, pending.get("intake_accounts", {}))
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            draft = drafts.get(identity)
            self.assertEqual(draft["intake_accounts"][fid], "Assets:Bank:New Current")
            self.assertNotIn(fid, draft.get("intake_account_pending", {}))
            refresh = client.app.state.data_refresh
            spec = draft["intake_account_specs"][fid]
            with patch.object(refresh, "request", wraps=refresh.request) as request:
                replayed = create_account(
                    self.settings,
                    spec["kind"],
                    spec["name"],
                    spec["currency"],
                    intake=(identity, fid),
                )
                request.assert_called_once_with(revision)
            self.assertEqual(replayed["account"], "Assets:Bank:New Current")
            with patch(
                "currency_settings.create_account",
                side_effect=AssertionError("Account was created twice"),
            ):
                self.assertEqual(client.post(path, json=body).status_code, 200)
            self.assertEqual(self.head(), revision)

    def test_continue_names_saved_accounts_if_the_next_declaration_is_busy(self):
        from currency_settings import create_account
        from ledger_lock import LedgerLockTimeout

        self.checkpoint("Declare fictional account")
        with self.client(worker=False) as client:
            identity, files = self.attach(
                client,
                "everyday January",
                [(name + ".csv", CSV, "text/csv") for name in ("Alder", "Maple")],
            )
            body = dict(
                choices={
                    file["id"]: dict(new_account=dict(kind="bank", name=name))
                    for file, name in zip(files, ("Alder", "Maple"), strict=True)
                }
            )

            def create(settings, kind, name, currency, **options):
                if name == "Maple":
                    raise LedgerLockTimeout
                return create_account(settings, kind, name, currency, **options)

            path = f"/api/drafts/{identity}/continue"
            with patch("currency_settings.create_account", side_effect=create):
                refused = client.post(path, json=body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Assets:Bank:Alder", refused.json()["detail"])
            with patch(
                "currency_settings.create_account", wraps=create_account
            ) as created:
                self.assertEqual(client.post(path, json=body).status_code, 200)
                self.assertEqual(
                    [call.args[2] for call in created.call_args_list], ["Maple"]
                )
