# Deployment checklist: Invoice_Health

This tool does not publish. A person publishes after the gates below pass.

## 1. Before publishing
- [x] Gate 1 Data contract: PASS
- [x] Gate 2 Numeric / KPI parity: PASS
- [ ] Gate 3 Interactions: PENDING
- [ ] Gate 4 Security (RLS): PENDING
- [ ] Gate 5 Business UAT: PENDING
- [ ] Open the .pbip in Power BI Desktop, refresh, and check there are no load errors
- [ ] Resolve the high-severity items in remediation_worklist.csv

## 2. Data sources and credentials
- [ ] Set Power Query parameter `Invoice Health Server` for the target environment
- [ ] Set Power Query parameter `Invoice Health Database` for the target environment
- [ ] Invoice Health: sqlserver `findw-sql.contoso.local` set credentials in the service; needs an on-premises data gateway if not reachable from the cloud

## 3. Publish (manual)
- [ ] Power BI Desktop > Publish to the target workspace, or
- [ ] commit the PBIP folder to the Git repository connected to the Fabric workspace and sync it
- [ ] Configure the scheduled refresh (match the Tableau extract schedule if there was one)

## 4. Security
- [ ] Role `Manager Security`: add members/groups in the service and test with View as role and real accounts
- [ ] Share through a Power BI app or workspace access (not 'Publish to web')

## 5. After publishing
- [ ] Compare the published numbers with Tableau (`python -m tableau2pbi live ...` is read-only)
- [ ] Business owner sign-off (Gate 5)
- [ ] Plan the Tableau workbook retirement with its owner
