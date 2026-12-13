# Hermes Finance CFO (`modules/finance-cfo`)

Изолированный финансовый контур собственника бизнеса для Hermes Agent (управленческий P&L, ДДС, реестр обязательств, двухшаговый импорт банковских выписок `.csv`/`.xlsx`/`.pdf` с защитой от дублей и экспорт управленческих отчётов).

- `plugin/` — плагин Hermes (`fin_dashboard`, `fin_record_tx`, `fin_list_tx`, `fin_import_preview`, `fin_import_commit`, `fin_obligations`, `fin_counterparties`, `fin_export_xlsx` и навык `finance-cfo`).
- `install.py` — установщик плагина и навыка в профиль `~/.hermes`.
