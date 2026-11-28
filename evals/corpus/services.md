# Service catalogue

## Billing Service

Billing Service calculates monthly charges. Billing Service depends on Ledger DB and Notification Service. Invoice API calls Billing Service to produce invoices.

## Search Service

Search Service powers product search. Search Service runs on cluster Orion. Its p95 latency target is 300 milliseconds.

## Notification Service

Notification Service sends email and SMS messages. Notification Service uses Swiftmail as its email provider.

## Ledger DB

Ledger DB is the Postgres cluster that stores account balances. Ledger DB runs on cluster Vega with one primary and two replicas.
