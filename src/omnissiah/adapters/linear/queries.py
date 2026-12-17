"""The GraphQL operations the Linear tracker adapter sends."""

from typing import Final

PAGE_SIZE: Final = 50
RELATION_PAGE_SIZE: Final = 250

_USER_FIELDS: Final = "id displayName app"

_ISSUE_FIELDS: Final = f"""
    id identifier title description url
    state {{ name type }}
    assignee {{ {_USER_FIELDS} }}
    delegate {{ {_USER_FIELDS} }}
    labels(first: 25) {{ nodes {{ name }} }}
    project {{ id name }}
    projectMilestone {{ id name }}
    estimate
    parent {{ identifier }}
"""

_VERSIONED_ISSUE_FIELDS: Final = f"{_ISSUE_FIELDS} updatedAt"

_PAGE_INFO: Final = "pageInfo { hasNextPage endCursor }"

VIEWER: Final = f"query Viewer {{ viewer {{ {_USER_FIELDS} }} }}"

ISSUE: Final = f"query Issue($id: String!) {{ issue(id: $id) {{ {_VERSIONED_ISSUE_FIELDS} }} }}"

ISSUES: Final = f"""
query Issues($filter: IssueFilter, $after: String) {{
  issues(filter: $filter, first: {PAGE_SIZE}, after: $after) {{
    nodes {{ {_ISSUE_FIELDS} }}
    {_PAGE_INFO}
  }}
}}
"""

UPDATED_ISSUES: Final = f"""
query UpdatedIssues($since: DateTimeOrDuration!, $after: String) {{
  issues(
    first: {PAGE_SIZE}
    after: $after
    orderBy: updatedAt
    filter: {{ updatedAt: {{ gte: $since }} }}
  ) {{
    nodes {{ {_ISSUE_FIELDS} updatedAt }}
    {_PAGE_INFO}
  }}
}}
"""

VIEWER_PROFILE: Final = f"query Viewer {{ viewer {{ {_USER_FIELDS} url }} }}"

_SESSION_OWNER: Final = "agentSession { appUser { id } }"

NEW_COMMENTS: Final = f"""
query NewComments($since: DateTimeOrDuration!, $after: String) {{
  comments(first: {PAGE_SIZE}, after: $after, filter: {{ createdAt: {{ gte: $since }} }}) {{
    nodes {{
      id body createdAt
      parent {{ id {_SESSION_OWNER} }}
      user {{ {_USER_FIELDS} }}
      botActor {{ id name }}
      externalUser {{ id displayName }}
      {_SESSION_OWNER}
      issue {{ {_ISSUE_FIELDS} }}
    }}
    {_PAGE_INFO}
  }}
}}
"""

ISSUE_COMMENTS: Final = f"""
query IssueComments($id: String!, $after: String) {{
  issue(id: $id) {{
    identifier
    comments(first: {PAGE_SIZE}, after: $after) {{
      nodes {{
        id body createdAt updatedAt
        parent {{ id }}
        user {{ {_USER_FIELDS} }}
        botActor {{ id name }}
        externalUser {{ id displayName }}
      }}
      {_PAGE_INFO}
    }}
  }}
}}
"""

COMMENT_CREATE: Final = """
mutation CommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) {
    success
    comment {
      id body createdAt
      parent { id }
      user { id displayName app }
      botActor { id name }
      externalUser { id displayName }
    }
  }
}
"""

COMMENT_UPDATE: Final = """
mutation CommentUpdate($id: String!, $input: CommentUpdateInput!) {
  commentUpdate(id: $id, input: $input) {
    success
    comment {
      id body createdAt updatedAt
      parent { id }
      user { id displayName app }
      botActor { id name }
      externalUser { id displayName }
    }
  }
}
"""

TEAM_STATES: Final = """
query TeamStates($id: String!) {
  issue(id: $id) {
    id
    team { states(first: 100) { nodes { id name type position } } }
  }
}
"""

ISSUE_UPDATE: Final = f"""
mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) {{
  issueUpdate(id: $id, input: $input) {{ success issue {{ {_VERSIONED_ISSUE_FIELDS} }} }}
}}
"""

ISSUE_ATTACHMENTS: Final = """
query IssueAttachments($id: String!, $url: String!) {
  issue(id: $id) { id attachments(first: 1, filter: { url: { eq: $url } }) { nodes { id } } }
}
"""

ATTACHMENT_LINK_URL: Final = """
mutation AttachmentLinkUrl($issueId: String!, $url: String!, $title: String!) {
  attachmentLinkURL(issueId: $issueId, url: $url, title: $title) { success }
}
"""

ISSUE_ID: Final = "query IssueId($id: String!) { issue(id: $id) { id } }"

ISSUE_RELATIONS: Final = f"""
query IssueRelations($id: String!) {{
  issue(id: $id) {{
    id
    relations(first: {RELATION_PAGE_SIZE}) {{ nodes {{ type relatedIssue {{ id }} }} }}
    inverseRelations(first: {RELATION_PAGE_SIZE}) {{ nodes {{ type issue {{ id }} }} }}
  }}
}}
"""

ISSUE_RELATION_CREATE: Final = """
mutation IssueRelationCreate($input: IssueRelationCreateInput!) {
  issueRelationCreate(input: $input) { success }
}
"""

PROJECT_DOCUMENTS: Final = f"""
query ProjectDocuments($id: String!, $after: String) {{
  project(id: $id) {{
    documents(first: {PAGE_SIZE}, after: $after) {{ nodes {{ id title content }} {_PAGE_INFO} }}
  }}
}}
"""

PROJECT_MILESTONES: Final = f"""
query ProjectMilestones($id: String!, $after: String) {{
  project(id: $id) {{
    projectMilestones(first: {PAGE_SIZE}, after: $after) {{
      nodes {{ id name sortOrder progress targetDate }} {_PAGE_INFO}
    }}
  }}
}}
"""

INITIATIVE_DOCUMENTS: Final = f"""
query InitiativeDocuments($id: String!, $after: String) {{
  initiative(id: $id) {{
    documents(first: {PAGE_SIZE}, after: $after) {{ nodes {{ id title content }} {_PAGE_INFO} }}
  }}
}}
"""

DOCUMENT_CREATE: Final = """
mutation DocumentCreate($input: DocumentCreateInput!) {
  documentCreate(input: $input) { success document { id title content } }
}
"""

DOCUMENT_UPDATE: Final = """
mutation DocumentUpdate($id: String!, $input: DocumentUpdateInput!) {
  documentUpdate(id: $id, input: $input) { success document { id title content } }
}
"""

PROJECTS: Final = f"""
query Projects($after: String) {{
  projects(first: {PAGE_SIZE}, after: $after) {{
    nodes {{
      id name archivedAt status {{ type }}
      teams(first: {PAGE_SIZE}) {{ nodes {{ key }} }}
      labels(first: {PAGE_SIZE}) {{ nodes {{ name }} }}
    }}
    {_PAGE_INFO}
  }}
}}
"""

INITIATIVES: Final = f"""
query Initiatives($after: String) {{
  initiatives(first: {PAGE_SIZE}, after: $after) {{
    nodes {{
      id name archivedAt status leadTeam {{ key }}
      projects(first: {PAGE_SIZE}) {{ nodes {{ id }} {_PAGE_INFO} }}
    }}
    {_PAGE_INFO}
  }}
}}
"""

INITIATIVE_PROJECTS: Final = f"""
query InitiativeProjects($id: String!, $after: String) {{
  initiative(id: $id) {{
    projects(first: {PAGE_SIZE}, after: $after) {{ nodes {{ id }} {_PAGE_INFO} }}
  }}
}}
"""

AGENT_SESSIONS: Final = f"""
query AgentSessions {{
  agentSessions(first: {PAGE_SIZE}, orderBy: updatedAt) {{
    nodes {{ id status appUser {{ id }} issue {{ identifier }} }}
  }}
}}
"""

AGENT_SESSION_CREATE_ON_ISSUE: Final = """
mutation AgentSessionCreateOnIssue($input: AgentSessionCreateOnIssue!) {
  agentSessionCreateOnIssue(input: $input) { success agentSession { id } }
}
"""

AGENT_SESSION_UPDATE: Final = """
mutation AgentSessionUpdate($id: String!, $input: AgentSessionUpdateInput!) {
  agentSessionUpdate(id: $id, input: $input) { success }
}
"""

AGENT_ACTIVITY_CREATE: Final = """
mutation AgentActivityCreate($input: AgentActivityCreateInput!) {
  agentActivityCreate(input: $input) { success }
}
"""

_SESSION_FIELDS: Final = f"""
    id createdAt updatedAt
    appUser {{ id }}
    creator {{ {_USER_FIELDS} }}
    comment {{ id }}
    issue {{ {_ISSUE_FIELDS} }}
"""

UPDATED_AGENT_SESSIONS: Final = f"""
query UpdatedAgentSessions($after: String) {{
  agentSessions(first: {PAGE_SIZE}, after: $after, orderBy: updatedAt) {{
    nodes {{ {_SESSION_FIELDS} }}
    {_PAGE_INFO}
  }}
}}
"""

PROMPT_ACTIVITIES: Final = f"""
query PromptActivities($since: DateTimeOrDuration!, $after: String) {{
  agentActivities(
    first: {PAGE_SIZE}
    after: $after
    filter: {{ type: {{ eq: "prompt" }}, createdAt: {{ gte: $since }} }}
  ) {{
    nodes {{
      id createdAt signal
      user {{ {_USER_FIELDS} }}
      content {{ ... on AgentActivityPromptContent {{ body }} }}
      agentSession {{ {_SESSION_FIELDS} }}
    }}
    {_PAGE_INFO}
  }}
}}
"""

TEAM_FOR_FILING: Final = """
query TeamForFiling($key: String!, $labels: [String!]!) {
  teams(first: 1, filter: { key: { eq: $key } }) {
    nodes {
      id triageEnabled
      states(first: 100) { nodes { id name type position } }
    }
  }
  issueLabels(first: 100, filter: { name: { in: $labels } }) {
    nodes { id name team { id } }
  }
}
"""

ISSUE_LABEL_CREATE: Final = """
mutation IssueLabelCreate($input: IssueLabelCreateInput!) {
  issueLabelCreate(input: $input) { success issueLabel { id } }
}
"""

ISSUE_CREATE: Final = f"""
mutation IssueCreate($input: IssueCreateInput!) {{
  issueCreate(input: $input) {{ success issue {{ {_VERSIONED_ISSUE_FIELDS} }} }}
}}
"""

FILE_UPLOAD: Final = """
mutation FileUpload($contentType: String!, $filename: String!, $size: Int!) {
  fileUpload(contentType: $contentType, filename: $filename, size: $size) {
    success
    uploadFile { uploadUrl assetUrl headers { key value } }
  }
}
"""

ATTACHMENT_CREATE: Final = """
mutation AttachmentCreate($input: AttachmentCreateInput!) {
  attachmentCreate(input: $input) { success }
}
"""

_DIRECTIVE_FIELDS: Final = "id url updatedAt content documentContent { id updatedAt }"

PROJECT_DIRECTIVE: Final = (
    f"query ProjectDirective($id: String!) {{ project(id: $id) {{ {_DIRECTIVE_FIELDS} }} }}"
)

INITIATIVE_DIRECTIVE: Final = (
    f"query InitiativeDirective($id: String!) {{ initiative(id: $id) {{ {_DIRECTIVE_FIELDS} }} }}"
)

DOCUMENT_CONTENT_HISTORY: Final = """
query DocumentContentHistory($id: String!) {
  documentContentHistory(id: $id) { success history { actorIds contentDataSnapshotAt } }
}
"""

DIRECTIVE_AUTHORS: Final = f"""
query DirectiveAuthors($ids: [ID!]) {{
  users(filter: {{ id: {{ in: $ids }} }}, includeDisabled: true, first: {PAGE_SIZE}) {{
    nodes {{ id app guest active }}
  }}
}}
"""

ISSUE_FOR_EDIT: Final = """
query IssueForEdit($id: String!, $labels: [String!]!) {
  issue(id: $id) { id team { id } }
  issueLabels(first: 100, filter: { name: { in: $labels } }) {
    nodes { id name team { id } }
  }
}
"""

ISSUE_ARCHIVED: Final = "query IssueArchived($id: String!) { issue(id: $id) { id archivedAt } }"

ISSUE_ARCHIVE: Final = "mutation IssueArchive($id: String!) { issueArchive(id: $id) { success } }"

ISSUE_UNARCHIVE: Final = (
    "mutation IssueUnarchive($id: String!) { issueUnarchive(id: $id) { success } }"
)

TEAMS_BY_KEY: Final = f"""
query TeamsByKey($keys: [String!]!) {{
  teams(first: {PAGE_SIZE}, filter: {{ key: {{ in: $keys }} }}) {{ nodes {{ id key }} }}
}}
"""

SEARCH_ISSUES: Final = f"""
query SearchIssues($term: String!, $filter: IssueFilter) {{
  searchIssues(term: $term, filter: $filter, first: {PAGE_SIZE}) {{
    nodes {{ identifier title url state {{ name type }} }}
  }}
}}
"""

_PROJECT_FIELDS: Final = "id name archivedAt status { type }"

PROJECT_STATUSES: Final = f"""
query ProjectStatuses {{ projectStatuses(first: {PAGE_SIZE}) {{ nodes {{ id type position }} }} }}
"""

PROJECT: Final = f"query Project($id: String!) {{ project(id: $id) {{ {_PROJECT_FIELDS} }} }}"

PROJECT_INITIATIVES: Final = f"""
query ProjectInitiatives($id: String!) {{
  project(id: $id) {{ id initiatives(first: {PAGE_SIZE}) {{ nodes {{ id }} }} }}
}}
"""

PROJECT_CREATE: Final = f"""
mutation ProjectCreate($input: ProjectCreateInput!) {{
  projectCreate(input: $input) {{ success project {{ {_PROJECT_FIELDS} }} }}
}}
"""

PROJECT_UPDATE: Final = f"""
mutation ProjectUpdate($id: String!, $input: ProjectUpdateInput!) {{
  projectUpdate(id: $id, input: $input) {{ success project {{ {_PROJECT_FIELDS} }} }}
}}
"""

PROJECT_ARCHIVED: Final = (
    "query ProjectArchived($id: String!) { project(id: $id) { id archivedAt } }"
)

PROJECT_ARCHIVE: Final = (
    "mutation ProjectArchive($id: String!) { projectArchive(id: $id) { success } }"
)

PROJECT_UNARCHIVE: Final = (
    "mutation ProjectUnarchive($id: String!) { projectUnarchive(id: $id) { success } }"
)

INITIATIVE_ID: Final = "query InitiativeId($id: String!) { initiative(id: $id) { id } }"

INITIATIVE_CREATE: Final = """
mutation InitiativeCreate($input: InitiativeCreateInput!) {
  initiativeCreate(input: $input) {
    success initiative { id name archivedAt status leadTeam { key } }
  }
}
"""

INITIATIVE_LEAD_TEAM_UPDATE: Final = f"""
mutation InitiativeLeadTeamUpdate($id: String!, $input: InitiativeUpdateInput!) {{
  initiativeUpdate(id: $id, input: $input) {{
    success
    initiative {{
      id name archivedAt status leadTeam {{ key }}
      projects(first: {PAGE_SIZE}) {{ nodes {{ id }} {_PAGE_INFO} }}
    }}
  }}
}}
"""

INITIATIVE_TO_PROJECT_CREATE: Final = """
mutation InitiativeToProjectCreate($input: InitiativeToProjectCreateInput!) {
  initiativeToProjectCreate(input: $input) { success }
}
"""
