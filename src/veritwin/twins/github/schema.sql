-- Stateful GitHub twin schema (idempotent DDL, foreign keys enabled).

CREATE TABLE IF NOT EXISTS github_repos (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    full_name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    private INTEGER NOT NULL DEFAULT 0,
    default_branch TEXT NOT NULL DEFAULT 'main',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_repos_owner
    ON github_repos (owner);

CREATE TABLE IF NOT EXISTS github_labels (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT 'ededed',
    description TEXT NOT NULL DEFAULT '',
    UNIQUE (repo_id, name)
);

CREATE TABLE IF NOT EXISTS _vt_github_comment_seq (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS github_milestones (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    creator TEXT NOT NULL DEFAULT 'system',
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    due_on TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    UNIQUE (repo_id, number)
);

CREATE INDEX IF NOT EXISTS idx_github_milestones_repo_state
    ON github_milestones (repo_id, state);

CREATE TABLE IF NOT EXISTS github_issues (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    author TEXT NOT NULL,
    assignee TEXT,
    assignees_json TEXT,
    locked INTEGER NOT NULL DEFAULT 0,
    active_lock_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    closed_by TEXT,
    state_reason TEXT,
    milestone_number INTEGER,
    UNIQUE (repo_id, number)
);

CREATE INDEX IF NOT EXISTS idx_github_issues_repo_state
    ON github_issues (repo_id, state);

CREATE TABLE IF NOT EXISTS github_issue_labels (
    issue_id INTEGER NOT NULL REFERENCES github_issues (id) ON DELETE CASCADE,
    label_id INTEGER NOT NULL REFERENCES github_labels (id) ON DELETE CASCADE,
    PRIMARY KEY (issue_id, label_id)
);

CREATE TABLE IF NOT EXISTS github_issue_comments (
    id INTEGER PRIMARY KEY,
    issue_id INTEGER NOT NULL REFERENCES github_issues (id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_issue_comments_issue
    ON github_issue_comments (issue_id);

CREATE TABLE IF NOT EXISTS github_pull_requests (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    head_branch TEXT NOT NULL,
    base_branch TEXT NOT NULL DEFAULT 'main',
    author TEXT NOT NULL,
    draft INTEGER NOT NULL DEFAULT 0,
    merged INTEGER NOT NULL DEFAULT 0,
    merged_at TEXT,
    merge_commit_sha TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (repo_id, number)
);

CREATE INDEX IF NOT EXISTS idx_github_pull_requests_repo_state
    ON github_pull_requests (repo_id, state);

CREATE TABLE IF NOT EXISTS github_pr_labels (
    pr_id INTEGER NOT NULL REFERENCES github_pull_requests (id) ON DELETE CASCADE,
    label_id INTEGER NOT NULL REFERENCES github_labels (id) ON DELETE CASCADE,
    PRIMARY KEY (pr_id, label_id)
);

CREATE TABLE IF NOT EXISTS github_pr_issue_comments (
    id INTEGER PRIMARY KEY,
    pr_id INTEGER NOT NULL REFERENCES github_pull_requests (id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_pr_issue_comments_pr
    ON github_pr_issue_comments (pr_id);

CREATE TABLE IF NOT EXISTS github_pr_reviews (
    id INTEGER PRIMARY KEY,
    pr_id INTEGER NOT NULL REFERENCES github_pull_requests (id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED')),
    body TEXT NOT NULL DEFAULT '',
    submitted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_pr_reviews_pr
    ON github_pr_reviews (pr_id);

-- Inline comments. The author and pull request come from the parent review.
CREATE TABLE IF NOT EXISTS github_pr_review_comments (
    id INTEGER PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES github_pr_reviews (id) ON DELETE CASCADE,
    path TEXT,
    line INTEGER,
    position INTEGER,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_pr_review_comments_review
    ON github_pr_review_comments (review_id);

CREATE TABLE IF NOT EXISTS github_repo_files (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
    branch TEXT NOT NULL DEFAULT 'main',
    path TEXT NOT NULL,
    content_text TEXT NOT NULL,
    sha TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (repo_id, branch, path)
);

CREATE INDEX IF NOT EXISTS idx_github_repo_files_repo_branch
    ON github_repo_files (repo_id, branch);
