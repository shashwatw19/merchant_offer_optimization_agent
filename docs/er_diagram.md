# Entity-Relationship (ER) Diagram

This document provides a simple, easy-to-read Entity-Relationship (ER) diagram derived from the BigQuery SQL schemas in [`sql/`](../sql/).

---

## 1. Core Silver Layer ER Diagram (`offers_silver`)

The Silver layer holds the cleansed, normalized relational model with enforced/documented Primary Keys (`PK`) and Foreign Keys (`FK`).

```mermaid
erDiagram
    MERCHANTS ||--o{ CAMPAIGNS : "runs"
    MERCHANTS ||--o{ TRANSACTIONS : "receives"
    MERCHANTS ||--o{ CUSTOMER_REVIEWS : "has"
    MERCHANTS ||--o{ MERCHANT_FEEDBACK : "reports"

    CUSTOMERS ||--o{ TRANSACTIONS : "makes"
    CUSTOMERS ||--o{ OFFER_SENDS : "receives"
    CUSTOMERS ||--o{ OFFER_REDEMPTIONS : "redeems"

    CAMPAIGNS ||--o{ OFFER_SENDS : "targets"
    CAMPAIGNS ||--o{ OFFER_REDEMPTIONS : "records"

    TRANSACTIONS ||--o| OFFER_REDEMPTIONS : "qualifies_for"

    CITY_MASTER ||--o{ CITY_MAPPING : "standardizes"

    MERCHANTS {
        STRING merchant_id PK
        STRING name
        STRING category
        STRING city
        STRING status
    }

    CUSTOMERS {
        STRING customer_id PK
        STRING city
        STRING segment
        STRING email
        STRING phone
        STRING account_number
        BOOL marketing_eligible
        STRING card_status
    }

    CAMPAIGNS {
        STRING campaign_id PK
        STRING merchant_id FK
        STRING objective
        DATE start_date
        DATE end_date
        NUMERIC min_spend
        NUMERIC cashback_pct
        NUMERIC cashback_cap
        NUMERIC budget
        STRING funding_type
        INT64 max_redemptions_per_customer
        STRING status
    }

    TRANSACTIONS {
        STRING txn_id PK
        STRING customer_id FK
        STRING merchant_id FK
        STRING card_number
        STRING account_number
        DATETIME txn_ts
        NUMERIC amount
        STRING txn_status
    }

    OFFER_SENDS {
        STRING send_id PK
        STRING campaign_id FK
        STRING customer_id FK
        DATETIME sent_at
        STRING delivery_status
        STRING channel
    }

    OFFER_REDEMPTIONS {
        STRING redemption_id PK
        STRING txn_id FK
        STRING campaign_id FK
        STRING customer_id FK
        NUMERIC awarded_cashback
        STRING status
        DATETIME awarded_at
    }

    CUSTOMER_REVIEWS {
        STRING review_id PK
        STRING merchant_id FK
        DATE review_date
        DATETIME collected_at
        NUMERIC rating
        STRING review_text
        STRING source_ref
    }

    MERCHANT_FEEDBACK {
        STRING feedback_id PK
        STRING merchant_id FK
        DATE event_date
        DATETIME recorded_at
        STRING feedback_text
        STRING source_ref
        STRING verification_status
    }

    CITY_MASTER {
        STRING city_id PK
        STRING city_standard_name
    }

    CITY_MAPPING {
        STRING city_id PK,FK
        STRING city_name PK
    }
```

> **Note:** All Silver entity tables (except `city_master` and `city_mapping`) also include `batch_id` (`STRING`) and `ingested_at` (`DATETIME`) audit columns.

---

## 2. Gold Layer & Alerting ER Diagram (`offers_gold`)

The Gold layer aggregates Silver tables into analytics marts and rule-driven alerts.

```mermaid
erDiagram
    SILVER_CAMPAIGNS ||--|| GOLD_CAMPAIGN_PROFILE : "enriches"
    SILVER_CAMPAIGNS ||--|| GOLD_CAMPAIGN_RESULTS : "summarizes"
    SILVER_CAMPAIGNS ||--o{ ALERTS : "triggers"

    SILVER_MERCHANTS ||--o{ GOLD_CAMPAIGN_PROFILE : "associated_with"
    SILVER_MERCHANTS ||--o{ GOLD_CAMPAIGN_RESULTS : "associated_with"
    SILVER_MERCHANTS ||--|| GOLD_MERCHANT_SPEND_PROFILE : "summarizes"
    SILVER_MERCHANTS ||--o{ ALERTS : "associated_with"

    RULE_CONFIG ||--o{ ALERTS : "configures_thresholds"

    GOLD_CAMPAIGN_PROFILE {
        STRING campaign_id PK,FK
        STRING merchant_id FK
        STRING merchant_name
        STRING merchant_category
        STRING merchant_city
        STRING objective
        DATETIME cmp_start_date
        DATETIME cmp_end_date
        NUMERIC min_spend
        NUMERIC cashback_pct
        NUMERIC cashback_cap
        NUMERIC budget
        STRING funding_type
        INT64 max_redemptions_per_customer
        STRING campaign_status
        STRING quality_flag
    }

    GOLD_CAMPAIGN_RESULTS {
        STRING campaign_id PK,FK
        STRING merchant_id FK
        DATETIME measurement_start_date
        DATETIME measurement_end_date
        INT64 targeted_customer_count
        INT64 delivered_customer_count
        INT64 redeeming_customer_count
        FLOAT64 redemption_rate_pct
        NUMERIC cashback_amt_awarded
        INT64 posted_txn_count
        NUMERIC posted_txn_amount
        STRING quality_flag
    }

    GOLD_MERCHANT_SPEND_PROFILE {
        STRING merchant_id PK,FK
        STRING merchant_name
        STRING merchant_category
        STRING merchant_city
        DATETIME period_start
        DATETIME period_end
        INT64 posted_txn_count
        NUMERIC posted_amount_total
        NUMERIC avg_txn_amount
        NUMERIC median_txn_amount
        INT64 distinct_customer_count
        STRING quality_flag
    }

    ALERTS {
        STRING alert_id PK
        STRING campaign_id FK
        STRING merchant_id FK
        STRING rule_id
        STRING metric_name
        NUMERIC metric_value
        NUMERIC threshold_value
        STRING status
        DATETIME created_at
        DATETIME resolved_at
        STRING summary
        STRING investigation_summary
    }

    RULE_CONFIG {
        STRING rule_id PK
        STRING parameter PK
        NUMERIC value
        STRING description
        DATETIME updated_at
    }
```

---

## 3. Supporting & Operational Tables

| Layer | Table | Primary Key | Purpose | Source SQL |
| :--- | :--- | :--- | :--- | :--- |
| **Bronze** | `*_raw` (8 tables) | — | Raw landing tables for `merchants`, `customers`, `campaigns`, `transactions`, `offer_sends`, `offer_redemptions`, `customer_reviews`, `merchant_feedback` | [`sql/bronze/`](../sql/bronze/) |
| **Bronze** | `file_load_tracker` | `entity_name` | Tracks latest loaded GCS CSV timestamp and batch ID per entity | [`01_create_file_tracker_table.sql`](../sql/setup/01_create_file_tracker_table.sql) |
| **Silver (DQ)** | `invalid_records` | — | Quarantine table for rejected Bronze rows with failure reasons and raw JSON | [`01_rejected_records.sql`](../sql/dq/01_rejected_records.sql) |
