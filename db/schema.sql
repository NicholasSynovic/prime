-- Git history mining schema: one repository per database.
-- Enable foreign keys on EVERY connection before opening a transaction.
PRAGMA foreign_keys = ON;
BEGIN;

CREATE TABLE commits (
  commit_oid TEXT PRIMARY KEY NOT NULL,
  tree_oid TEXT NOT NULL,
  author_name TEXT NOT NULL, 
    author_email TEXT NOT NULL,
  author_epoch INTEGER NOT NULL, 
author_tz_offset TEXT NOT NULL,
  committer_name TEXT NOT NULL, 
committer_email TEXT NOT NULL,
  committer_epoch INTEGER NOT NULL, 
committer_tz_offset TEXT NOT NULL,
  message_encoding TEXT, 
message_text TEXT NOT NULL,
  raw_commit BLOB
);


-- CREATE TABLE commit_parents (
--   commit_oid TEXT NOT NULL REFERENCES commits(commit_oid),
--   parent_index INTEGER NOT NULL CHECK(parent_index >= 1),
--   -- Raw OID may refer to a parent outside the imported history.
--   parent_commit_oid TEXT NOT NULL,
--   PRIMARY KEY(commit_oid,parent_index)
-- );
--
-- CREATE INDEX commit_parents_by_parent ON commit_parents(parent_commit_oid);
--
-- CREATE TABLE refs (
--   ref_name TEXT PRIMARY KEY NOT NULL,
--   target_object_oid TEXT,
--   symbolic_target TEXT,
--   peeled_commit_oid TEXT REFERENCES commits(commit_oid),
--   CHECK(target_object_oid IS NOT NULL OR symbolic_target IS NOT NULL)
-- );
-- CREATE INDEX refs_by_commit ON refs(peeled_commit_oid);
-- CREATE TABLE commit_diffs (
--   diff_id INTEGER PRIMARY KEY,
--   commit_oid TEXT NOT NULL REFERENCES commits(commit_oid),
--   base_commit_oid TEXT REFERENCES commits(commit_oid),
--   -- NULL base means the empty tree, never a missing parent.
--   diff_profile TEXT NOT NULL
-- );
-- CREATE UNIQUE INDEX commit_diff_with_base ON commit_diffs(commit_oid,base_commit_oid,diff_profile) WHERE base_commit_oid IS NOT NULL;
-- CREATE UNIQUE INDEX commit_diff_empty_base ON commit_diffs(commit_oid,diff_profile) WHERE base_commit_oid IS NULL;
-- CREATE TABLE path_changes (
--   diff_id INTEGER NOT NULL REFERENCES commit_diffs(diff_id),
--   change_index INTEGER NOT NULL CHECK(change_index >= 1),
--   change_type TEXT NOT NULL,
--   old_path BLOB, new_path BLOB,
--   old_object_oid TEXT, new_object_oid TEXT,
--   old_mode TEXT, new_mode TEXT,
--   similarity_score INTEGER CHECK(similarity_score BETWEEN 0 AND 100),
--   PRIMARY KEY(diff_id,change_index),
--   CHECK(old_path IS NOT NULL OR new_path IS NOT NULL)
-- );
-- CREATE TABLE commit_trailers (
--   commit_oid TEXT NOT NULL REFERENCES commits(commit_oid),
--   ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
--   trailer_key TEXT NOT NULL, trailer_value TEXT NOT NULL,
--   PRIMARY KEY(commit_oid,ordinal)
-- );
-- CREATE TABLE capture_snapshots (
--   snapshot_id INTEGER PRIMARY KEY,
--   captured_at_epoch INTEGER NOT NULL,
--   source TEXT
-- );
-- CREATE TABLE commit_notes (
--   snapshot_id INTEGER NOT NULL REFERENCES capture_snapshots(snapshot_id),
--   notes_ref TEXT NOT NULL, notes_ref_tip_oid TEXT NOT NULL,
--   commit_oid TEXT NOT NULL REFERENCES commits(commit_oid),
--   note_content BLOB NOT NULL,
--   PRIMARY KEY(snapshot_id,notes_ref,commit_oid)
-- );
-- CREATE INDEX commit_notes_by_commit ON commit_notes(commit_oid);
-- CREATE TABLE signature_checks (
--   check_id INTEGER PRIMARY KEY,
--   commit_oid TEXT NOT NULL REFERENCES commits(commit_oid),
--   checked_at_epoch INTEGER NOT NULL, verifier_context TEXT NOT NULL,
--   status TEXT NOT NULL CHECK(status IN ('G','B','U','X','Y','R','E','N')),
--   trust_level TEXT, signer_name TEXT, key_id TEXT,
--   fingerprint TEXT, primary_fingerprint TEXT, verification_output TEXT
-- );
-- CREATE INDEX signature_checks_by_commit ON signature_checks(commit_oid);
-- CREATE TABLE reflog_entries (
--   snapshot_id INTEGER NOT NULL REFERENCES capture_snapshots(snapshot_id),
--   ref_name TEXT NOT NULL,
--   ordinal INTEGER NOT NULL CHECK(ordinal >= 0), -- 0 = newest in captured log
--   old_object_oid TEXT, new_object_oid TEXT,
--   new_commit_oid TEXT REFERENCES commits(commit_oid),
--   actor_name TEXT, actor_email TEXT,
--   event_epoch INTEGER, event_tz_offset TEXT, message TEXT,
--   PRIMARY KEY(snapshot_id,ref_name,ordinal)
-- );
-- CREATE INDEX reflog_entries_by_commit ON reflog_entries(new_commit_oid);
-- CREATE TABLE mailmap_rules (
--   snapshot_id INTEGER NOT NULL REFERENCES capture_snapshots(snapshot_id),
--   rule_ordinal INTEGER NOT NULL CHECK(rule_ordinal >= 1),
--   match_name TEXT, match_email TEXT NOT NULL,
--   canonical_name TEXT, canonical_email TEXT,
--   PRIMARY KEY(snapshot_id,rule_ordinal),
--   CHECK(canonical_name IS NOT NULL OR canonical_email IS NOT NULL)
-- );
-- CREATE VIEW missing_commit_parents AS
-- SELECT p.* FROM commit_parents p
-- LEFT JOIN commits c ON c.commit_oid = p.parent_commit_oid
-- WHERE c.commit_oid IS NULL;
PRAGMA user_version = 1;
COMMIT;

