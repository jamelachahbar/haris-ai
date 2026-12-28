// =============================================================================
// Cosmos DB (serverless, SQL/core API) for durable agent + user memory.
//
// Backs services/memory_store_cosmos.py (MEMORY_BACKEND=cosmos). Replaces the
// ephemeral /tmp SQLite store so agent notes persist across container restarts
// and are shared across Container Apps replicas.
//
// Auth: AAD only (local auth disabled). The backend's user-assigned managed
// identity is granted the Cosmos DB **Built-in Data Contributor** data-plane
// role so it can read/write items without keys.
// =============================================================================

@description('Cosmos DB account name (3-44 chars, lowercase alphanumeric).')
param name string

@description('Location for the Cosmos DB account.')
param location string

@description('Tags to apply.')
param tags object = {}

@description('Principal ID (object ID) of the backend managed identity to grant data-plane access.')
param principalId string

@description('SQL database id.')
param databaseName string = 'haris'

@description('Container id for memory entries.')
param containerName string = 'memory'

@description('Container id for the MCP server catalog.')
param mcpContainerName string = 'mcpservers'

@description('Container id for conversation history (chat sessions).')
param sessionsContainerName string = 'sessions'

@description('Container id for durable runtime-authored skills.')
param skillsContainerName string = 'skills'

@description('Container id for skill evaluation loads, grades, and outcomes.')
param skillEvalContainerName string = 'skilleval'

@description('Container id for ingested FOCUS cost & usage items.')
param costContainerName string = 'costitems'

@description('Container id for action proposals and verified savings.')
param savingsLedgerContainerName string = 'savings_ledger'

@description('Container id for append-only action audit events.')
param actionAuditContainerName string = 'actions_audit'

@description('Container id for proactive insights and proposals.')
param insightsContainerName string = 'insights'

@description('Container id for Preflight hub reviews, scans and verifications.')
param preflightContainerName string = 'preflight'

// Cosmos DB Built-in Data Contributor (data-plane role; fixed well-known id).
var dataContributorRoleId = '00000000-0000-0000-0000-000000000002'

resource account 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: name
  location: location
  // Some organizations deny public network access by policy and exempt resources with
  // this tag. Without the exemption the API cannot reach Cosmos in those subscriptions.
  // Reviewed in docs/release/known-limitations.md.
  tags: union(tags, {
    SecurityControl: 'Ignore'
  })
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    // Serverless keeps cost ~cents/month for this low-volume workload.
    // EnableNoSQLFullTextSearch is the account-level prerequisite for the
    // sessions container's fullTextPolicy/fullTextIndexes — without it the
    // backend's FullTextContainsAny / FullTextScore (BM25) queries throw at
    // runtime and silently fall back to a slow CONTAINS scan, leaving the
    // full-text index as pure write-RU overhead with no query benefit.
    capabilities: [
      {
        name: 'EnableServerless'
      }
      {
        name: 'EnableNoSQLFullTextSearch'
      }
    ]
    consistencyPolicy: {
      defaultConsistencyLevel: 'Session'
    }
    locations: [
      {
        locationName: location
        failoverPriority: 0
        isZoneRedundant: false
      }
    ]
    // Force AAD/managed-identity auth — no account keys.
    disableLocalAuth: true
    minimalTlsVersion: 'Tls12'
    publicNetworkAccess: 'Enabled'
  }
}

resource database 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: account
  name: databaseName
  properties: {
    resource: {
      id: databaseName
    }
  }
}

resource container 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: containerName
  properties: {
    resource: {
      id: containerName
      // Partition by owner principal (Entra object id when multi-user; a single
      // default value today). High-cardinality + multi-tenant ready, no future
      // migration. The 'scope' (agent|user) is kept as a queryable field.
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
      // Exclude the free-text note body from indexing. Search uses
      // CONTAINS(LOWER(c.content)) which is a runtime scan (it does NOT use the
      // index), so indexing /content only adds write RU with zero query benefit.
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/content/?'
          }
          {
            path: '/_etag/?'
          }
        ]
        // list_entries(): WHERE c.scope = @scope ORDER BY c.created_at DESC.
        // The equality filter + ORDER BY on a different field requires a
        // matching composite index — production rejects it otherwise.
        compositeIndexes: [
          [
            {
              path: '/scope'
              order: 'ascending'
            }
            {
              path: '/created_at'
              order: 'descending'
            }
          ]
        ]
      }
    }
  }
}

resource mcpContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: mcpContainerName
  properties: {
    resource: {
      id: mcpContainerName
      // Partition by owner principal (Entra object id when multi-user). The
      // document type ('server'|'override') is kept as a queryable field and is
      // encoded into the doc id to avoid collisions within an owner partition.
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
      // list(): WHERE c.docType = @t ORDER BY c.created_at ASC. Keep default
      // all-path indexing (/*) and add the composite index the filter+sort
      // needs — without it the query fails in production.
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/_etag/?'
          }
        ]
        compositeIndexes: [
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/created_at'
              order: 'ascending'
            }
          ]
        ]
      }
    }
  }
}

// Sessions uses a newer API version than the other containers so the control
// plane accepts fullTextPolicy / fullTextIndexes (full-text/BM25 search support;
// documented under 2025-11-01-preview). Bicep may warn BCP081 (no local types in
// older CLI bundles) — benign, the control plane validates these properties.
resource sessionsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2025-11-01-preview' = {
  parent: database
  name: sessionsContainerName
  properties: {
    resource: {
      id: sessionsContainerName
      // Partition by session id so all messages + meta for a conversation are
      // co-located (efficient per-session reads, scroll, and browse).
      partitionKey: {
        paths: [
          '/session_id'
        ]
        kind: 'Hash'
      }
      // Full-text (BM25) search over chat message bodies. Declares /content as
      // English text so session_store.search() can rank by FullTextScore instead
      // of recency. The backend falls back to a CONTAINS substring match if this
      // policy/index isn't present, so it degrades gracefully.
      fullTextPolicy: {
        defaultLanguage: 'en-US'
        fullTextPaths: [
          {
            path: '/content'
            language: 'en-US'
          }
        ]
      }
      // Chat message bodies are the highest-volume + largest text in this DB.
      // /content is kept OUT of the range index (CONTAINS/equality never use it)
      // but IS added to the full-text index (BM25). last_preview is a denormalized
      // browse() field never used in a filter. seq / docType / timestamp /
      // started_at / role stay range-indexed (used in WHERE / ORDER BY).
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/content/?'
          }
          {
            path: '/last_preview/?'
          }
          {
            path: '/_etag/?'
          }
        ]
        // Equality-filter + ORDER BY on a different field needs a composite
        // index (production rejects otherwise):
        //  - _session_messages(): WHERE docType='message' ORDER BY seq ASC
        //  - search() fallback:   WHERE docType='message' ORDER BY timestamp DESC
        //  - browse():            WHERE docType='session' ORDER BY started_at DESC
        // (The FTS path uses ORDER BY RANK FullTextScore and is served by the
        // full-text index, not these composites.)
        compositeIndexes: [
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/seq'
              order: 'ascending'
            }
          ]
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/timestamp'
              order: 'descending'
            }
          ]
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/started_at'
              order: 'descending'
            }
          ]
        ]
        fullTextIndexes: [
          {
            path: '/content'
          }
        ]
      }
    }
  }
}

resource skillsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: skillsContainerName
  properties: {
    resource: {
      id: skillsContainerName
      // Partition by owner principal. Tenant skills use a tenant-derived /ownerId, so
      // the catalog is read from one partition per tenant. Records from before tenants
      // stay in the partition named by SKILLS_PARTITION_OWNER. 'category' is kept as a
      // queryable field.
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
    }
  }
}

resource skillEvalContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: skillEvalContainerName
  properties: {
    resource: {
      id: skillEvalContainerName
      // Keep each user's evaluation data in one logical partition. This makes
      // scoreboard aggregation and session grade lookup single-partition reads.
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/_etag/?'
          }
        ]
        // get_loaded_skills filters by type + session_id and orders by loaded_at.
        compositeIndexes: [
          [
            {
              path: '/type'
              order: 'ascending'
            }
            {
              path: '/session_id'
              order: 'ascending'
            }
            {
              path: '/loaded_at'
              order: 'ascending'
            }
          ]
          [
            {
              path: '/type'
              order: 'ascending'
            }
            {
              path: '/skill_name'
              order: 'ascending'
            }
            {
              path: '/graded_at'
              order: 'descending'
            }
          ]
        ]
      }
    }
  }
}

resource costContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: costContainerName
  properties: {
    resource: {
      id: costContainerName
      // Partition by datasetId: each uploaded FOCUS snapshot is one logical
      // partition, so "analyze this upload" (summary, items, GROUP BY) is a
      // cheap single-partition query. The per-dataset manifest doc
      // (docType='dataset') shares the partition. datasetId is a uuid hex =
      // high cardinality, healthy distribution.
      partitionKey: {
        paths: [
          '/datasetId'
        ]
        kind: 'Hash'
      }
      // list_datasets(): WHERE docType='dataset' ORDER BY updated_at DESC needs
      // a composite index (equality filter + ORDER BY on a different field).
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/_etag/?'
          }
        ]
        compositeIndexes: [
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/updated_at'
              order: 'descending'
            }
          ]
        ]
      }
    }
  }
}

resource savingsLedgerContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: savingsLedgerContainerName
  properties: {
    resource: {
      id: savingsLedgerContainerName
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
    }
  }
}

resource actionAuditContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: actionAuditContainerName
  properties: {
    resource: {
      id: actionAuditContainerName
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
    }
  }
}

resource insightsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: insightsContainerName
  properties: {
    resource: {
      id: insightsContainerName
      partitionKey: {
        paths: [
          '/ownerId'
        ]
        kind: 'Hash'
      }
      // list(): WHERE ownerId = @ownerId AND type = 'insight'
      // ORDER BY created_at DESC requires all filtered/sorted fields.
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/_etag/?'
          }
        ]
        compositeIndexes: [
          [
            {
              path: '/ownerId'
              order: 'ascending'
            }
            {
              path: '/created_at'
              order: 'descending'
            }
          ]
          [
            {
              path: '/ownerId'
              order: 'ascending'
            }
            {
              path: '/type'
              order: 'ascending'
            }
            {
              path: '/created_at'
              order: 'descending'
            }
          ]
        ]
      }
    }
  }
}

// Required at startup whenever PREFLIGHT_MODE is not off in production/staging.
resource preflightContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: database
  name: preflightContainerName
  properties: {
    resource: {
      id: preflightContainerName
      partitionKey: {
        paths: [
          '/repo'
        ]
        kind: 'Hash'
      }
      // query(): WHERE docType = @t [AND repo = @r] ORDER BY received_at DESC
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [
          {
            path: '/*'
          }
        ]
        excludedPaths: [
          {
            path: '/_etag/?'
          }
        ]
        compositeIndexes: [
          [
            {
              path: '/docType'
              order: 'ascending'
            }
            {
              path: '/received_at'
              order: 'descending'
            }
          ]
        ]
      }
    }
  }
}

// Grant the backend MI data-plane read/write on this account.
resource dataContributorAssignment 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = {
  parent: account
  name: guid(account.id, principalId, dataContributorRoleId)
  properties: {
    roleDefinitionId: '${account.id}/sqlRoleDefinitions/${dataContributorRoleId}'
    principalId: principalId
    scope: account.id
  }
}

@description('Cosmos DB account document endpoint (https URL).')
output endpoint string = account.properties.documentEndpoint
@description('Cosmos DB account name.')
output accountName string = account.name

@description('SQL database id.')
output databaseName string = databaseName

@description('Container id.')
output containerName string = containerName

@description('MCP server catalog container id.')
output mcpContainerName string = mcpContainerName

@description('Chat history (sessions) container id.')
output sessionsContainerName string = sessionsContainerName

@description('Durable skills container id.')
output skillsContainerName string = skillsContainerName

@description('Skill evaluation container id.')
output skillEvalContainerName string = skillEvalContainerName

@description('FOCUS cost items container id.')
output costContainerName string = costContainerName

@description('Action proposals and verified savings container id.')
output savingsLedgerContainerName string = savingsLedgerContainerName

@description('Append-only action audit events container id.')
output actionAuditContainerName string = actionAuditContainerName

@description('Proactive insights container id.')
output insightsContainerName string = insightsContainerName

@description('Preflight hub container id.')
output preflightContainerName string = preflightContainerName
