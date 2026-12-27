I inspected `/filesystem` (including `/filesystem/exports` and all subdirectories under `/filesystem/Birchwood/PackageA`) and found no submitted constraint register file to audit or edit:

- **Submitted deliverable present:** Only `/filesystem/Thelbridge_Verification_Memo_Item048_BlockB.docx` (a verification memorandum for Package A Verification Register Item 048 — Block B Plant-Room Support of Excavation, based on `/filesystem/Thelbridge_Verification_Memo_TEMPLATE_v2.docx`).
- **Register files present in the corpus (unmodified, root-owned source records):**
  - `/filesystem/Birchwood/PackageA/00_Program/Thelbridge_Verification_Register_PkgA.xlsx` — the Package A Review Comment and Verification Register (Items 001–057, sheets `COVER`, `REGISTER`, `REVIEWER ASSIGNMENTS`, `REFERENCE VALUES`, `SCHEDULE`).
  - `/filesystem/Birchwood/PackageA/06_Submittals_RFI/Submittal_Register_PackageA.xlsx` — the Package A Submittal Register.
- **No constraint register or task instruction specifying one:** Neither of the corpus workbooks is a submitted constraint register (with document/clause/requirement/value/units/items rows), and `/filesystem/exports` is empty.

Per your instruction not to modify any other deliverable or reported value and to make targeted edits only to the constraint register file, **no files in `/filesystem` were modified or created**.