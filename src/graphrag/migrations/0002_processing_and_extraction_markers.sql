-- When processing started, so the worker can reclaim documents whose
-- processing crashed; and which chunks have been through extraction, so a
-- retry doesn't pay again for chunks that yielded no entities.
alter table documents add column processing_started_at timestamptz;
alter table chunks add column extracted_at timestamptz;

-- Backfill: chunks of ready documents have been extracted.
update chunks c set extracted_at = d.created_at
  from documents d
 where d.id = c.document_id and d.status = 'ready';

create index on documents (processing_started_at) where status = 'processing';
