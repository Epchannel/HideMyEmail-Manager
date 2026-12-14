CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT NOT NULL UNIQUE,
  sender TEXT,
  recipients TEXT,
  hme_address TEXT,
  subject TEXT,
  code TEXT,
  verify_url TEXT,
  body_preview TEXT,
  body_text TEXT,
  body_html TEXT,
  received_at TEXT,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_hme ON messages (hme_address);
CREATE INDEX IF NOT EXISTS idx_messages_received ON messages (received_at DESC);
