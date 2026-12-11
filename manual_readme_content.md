## Prerequisites

### SOAR Webhooks

To configure this connector, the Webhooks feature must be enabled on your Splunk SOAR deployment. You can enable this feature in the Administration settings.

The port used for webhooks (default 3500/tcp) must be open to all IPs.
For commercial SOAR Cloud stacks, this is the default.
For FedRAMP stacks, contact support to open the port.
For on-prem customers, this is managed by your own firewall.

### Azure AD Admin Role Requirements

To configure this connector, you need appropriate Azure AD administrative privileges. The following roles can perform the required setup tasks:

#### **Required Roles (Least Privilege Options)**

- **Application Administrator** - Can create and manage app registrations, enterprise applications, and grant admin consent for application permissions
- **Cloud Application Administrator** - Similar to Application Administrator but with some limitations on on-premises applications
- **Privileged Role Administrator** - Can grant admin consent for any application permissions
- **Global Administrator** - Has full administrative access

For **least privilege access**, use the **Application Administrator** role, which provides the minimum necessary permissions to:

- Create and configure app registrations
- Upload certificates for Certificate Based Authentication (CBA)
- Configure API permissions
- Grant admin consent for application permissions
- Manage enterprise application settings

## Step-by-Step Configuration

### Step 1: Azure AD App Registration

1. **Create Application**

   - Navigate to [Azure Portal](https://portal.azure.com)
   - Go to **Azure Active Directory** → **App registrations** → **New registration**
   - **Name**: Enter descriptive name (e.g., "SOAR-MSGraph-Connector")
   - **Supported account types**: "Accounts in this organizational directory only"
   - **Redirect URI**: Leave blank (configured later)
   - Click **Register**

1. **Note Required IDs**

   - Copy **Application (client) ID** from Overview page
   - Copy **Directory (tenant) ID** from Overview page
   - Save these values for SOAR asset configuration

### Step 2: Configure Authentication Method

Choose one of the following authentication methods:

#### Option A: OAuth Authentication (Client Secret)

1. **Create Client Secret**
   - Go to **Certificates & secrets** → **New client secret**
   - Enter description and select expiration period
   - Click **Add** and copy the secret value immediately
   - **Important**: Secret cannot be retrieved after closing the window

#### Option B: Certificate Based Authentication (CBA)

1. **Generate Certificate** (if you don't have one)

   \# Generate private key <br>
   `openssl genpkey -algorithm RSA -out private_key.pem`

   \# Generate certificate (valid for 365 days) <br>
   `openssl req -new -x509 -key private_key.pem -out certificate.pem -days 365`

1. **Upload Certificate**

   - Go to **Certificates & secrets** → **Certificates** → **Upload Certificate**
   - Select your certificate file (.crt/.pem)
   - Enter description and note the **thumbprint**

### Step 3: Understanding Microsoft Graph Permissions

Microsoft Graph uses two types of permissions:

#### **Application Permissions** (Recommended for Production)

- **What they are**: Allow the app to access data without a signed-in user
- **When to use**: For automated scenarios, background processing, and admin operations
- **Requires**: Admin consent in Azure AD
- **Scope**: Organization-wide access

#### **Delegated Permissions** (For User-Specific Access)

- **What they are**: Allow the app to act on behalf of a signed-in user
- **When to use**: For interactive scenarios or single-user access
- **Requires**: User consent (and admin consent for high-privilege permissions)
- **Scope**: Limited to what the signed-in user can access

### Step 4: Configure API Permissions

#### **For Test Connectivity (Minimum Required)**

To successfully run Test Connectivity, you need at least one of these permissions:

- **Application**: `User.Read.All` (to verify app can access Graph API)
- **Delegated**: `User.Read` (to verify user authentication)

#### **Permission Categories by Functionality**

**Email Operations**

- `Mail.Read` - Read emails, search messages, polling
- `Mail.ReadWrite` - Copy, move, delete, update emails, create folders, and create attachment upload sessions
- `Mail.Send` - Send emails; Vault attachments also require `Mail.ReadWrite`

**User & Group Management**

- `User.Read.All` - List users, resolve names (Application)
- `User.Read` - Basic user info (Delegated)
- `Group.Read.All` - List groups, group members, group calendars

**Calendar Operations**

- `Calendars.Read` - List calendar events
- `Calendars.ReadWrite` - Delete calendar events

**Mailbox Settings**

- `MailboxSettings.Read` - Out-of-office status, mail rules
- `MailboxSettings.ReadWrite` - Modify mail rules

#### **Add Permissions in Azure AD**

1. Go to **API Permissions** → **Add a permission** → **Microsoft Graph**
1. Choose **Application permissions** (recommended) or **Delegated permissions**
1. Select permissions based on your use case (see Action Permissions Table below)
1. Click **Add permissions**
1. Click **Grant admin consent for [your organization]**
1. Confirm the consent

### Step 5: Configure SOAR Asset

1. **Create Asset in SOAR**

   - Navigate to your SOAR instance
   - Create new asset for "Microsoft 365"
   - Fill in the following required fields:
     - **Tenant**: Directory (tenant) ID from Step 1
     - **Application ID**: Application (client) ID from Step 1
     - **Authentication type**: Choose OAuth, CBA, or Automatic

1. **Configure Authentication Settings**

   **For OAuth:**

   - **Application Secret**: Client secret from Step 2A
   - **Admin Access Required**: Check for admin permissions
   - **Admin Consent Already Provided**: Uncheck initially

   **For CBA:**

   - **Certificate Thumbprint**: From Step 2B
   - **Certificate Private Key (.PEM)**: Your private key content
   - **Admin Consent Already Provided**: Must be checked

   **For Automatic:**

   - Provide both OAuth and CBA parameters
   - OAuth takes priority, falls back to CBA if needed

1. **Configure Redirect URL**

   - Save the asset to generate its initial webhook settings.
   - Scroll down to the **Webhook Settings**, and ensure the following are set. If making any updates, save the asset again.
     - **Enable webhooks for this asset**: checked
     - **Webhooks require SOAR authentication**: unchecked
     - **Allow requests from these IPs**: All IPv4 and IPv6 addresses (`0.0.0.0/0` and `::/0`)
     - **Pass these headers to the webhook handler**: empty
   - Copy the **Route URL** from the webhook settings, which ends with `/result`
     - Example: `https://<splunk_soar_host>:3500/webhook/microsoft365_cdcb0c71-162d-4fd5-8098-d6d93f36e90d/<asset_id>/result`
   - Go back to Azure Portal → App registrations → Authentication
   - Click **Add a platform** → **Web**
   - Add this complete URL as a redirect URI
   - **Important**: Also configure the Base URL in SOAR at **Administration > Company Settings > Info**

### Step 6: Test Connectivity

#### **What Test Connectivity Does**

Test Connectivity verifies that:

- Your authentication credentials are valid
- SOAR can communicate with Microsoft Graph APIs
- The configured permissions are sufficient
- Network connectivity is working properly

#### **Required Permissions for Test Connectivity**

Test Connectivity needs at least one of these permissions:

- **Application permissions**: `User.Read.All`
- **Delegated permissions**: `User.Read`

#### **OAuth Authentication Flow**

1. **Initial Setup**:

   - Ensure **Admin Consent Already Provided** is **unchecked** for first run
   - Click **TEST CONNECTIVITY**
   - A popup will display an authorization URL

1. **Authorization Process**:

   - Open the URL in a new browser tab (same browser as SOAR)
   - Sign in with your Azure AD admin account
   - Review the requested permissions
   - Click **Accept** to grant consent
   - Close the browser tab when instructed

1. **Verification**:

   - Return to SOAR and check for "Test Connectivity Passed" message
   - For subsequent tests, check **Admin Consent Already Provided** to skip interactive flow

#### **Certificate Based Authentication (CBA) Flow**

1. **Prerequisites**:

   - Ensure **Admin Consent Already Provided** is **checked**
   - Verify certificate thumbprint and private key are correctly configured

1. **Test Process**:

   - Click **TEST CONNECTIVITY**
   - No browser interaction required
   - Check for "Test Connectivity Passed" message

#### **Non-Admin OAuth Flow**

1. **Configuration**:

   - Uncheck **Admin Access Required**
   - Provide **Access Scope** with appropriate permissions
   - Example: `https://graph.microsoft.com/User.Read https://graph.microsoft.com/Calendars.Read`

1. **Test Process**:

   - Follow the same OAuth flow as above
   - User will consent to the specific scopes requested

## Action-Specific Permissions Reference

### Quick Permission Sets

#### **Minimum Set (Test Connectivity Only)**

- **Application**: `User.Read.All`
- **Delegated**: `User.Read`

#### **Email Operations Set**

- **Read-only**: `Mail.Read` + `User.Read.All`
- **Full email management**: `Mail.ReadWrite` + `Mail.Send` + `User.Read.All`

#### **Calendar Operations Set**

- **Read-only**: `Calendars.Read` + `User.Read.All`
- **Full calendar management**: `Calendars.ReadWrite` + `User.Read.All`
- **Group calendars**: `Group.Read.All`

#### **User & Group Management Set**

- **Basic**: `User.Read.All` + `Group.Read.All`
- **Advanced**: Add `GroupMember.Read.All` for detailed group operations

#### **Mail Rule Management Set**

- **Read-only rule access**: `MailboxSettings.Read`
- **Rule management**: `MailboxSettings.ReadWrite` for `disable rule` and `delete rule`

### Detailed Action Permissions Table

| Action | Minimum Required (Del) | Full Functionality (App) | Notes |
|--------|------------------|--------------------|---------|
| **Test Connectivity** | `User.Read.All` (App) or `User.Read` (Del) | Same as minimum | Required for all authentication |
| **Email Actions** | | | |
| get email | `Mail.Read` | `Mail.Read` | Basic email reading |
| get email properties | `Mail.ReadBasic` | `Mail.Read` | ReadBasic for headers only |
| get mailbox messages | `Mail.Read` | `Mail.Read` | Requires read permissions |
| run query | `Mail.Read` | `Mail.Read` | Search emails |
| copy email | `Mail.ReadWrite` | `Mail.ReadWrite` | Requires write permissions |
| move email | `Mail.ReadWrite` | `Mail.ReadWrite` | Requires write permissions |
| delete email | `Mail.ReadWrite` | `Mail.ReadWrite` | Requires write permissions |
| update email | `Mail.ReadWrite` | `Mail.ReadWrite` | Requires write permissions |
| send email | `Mail.Send` | `Mail.Send` + `Mail.ReadWrite` | Mail.ReadWrite is required only when attachments are supplied |
| block/unblock sender | `Mail.ReadWrite` | `Mail.ReadWrite` | Uses beta API |
| **Folder Actions** | | | |
| list folders | `Mail.ReadBasic` | `Mail.Read` | ReadBasic for folder list only |
| create folder | `Mail.ReadWrite` | `Mail.ReadWrite` | Requires write permissions |
| get folder id | `Mail.ReadBasic` | `Mail.Read` | ReadBasic sufficient |
| **Calendar Actions** | | | |
| list events (user) | `Calendars.Read` | `Calendars.Read` | User calendar only |
| list events (group) | `Group.Read.All` | `Group.Read.All` | App permissions not supported |
| delete event | `Calendars.ReadWrite` | `Calendars.ReadWrite` | Requires write permissions |
| **User/Group Actions** | | | |
| list users | `User.ReadBasic.All` | `User.Read.All` | ReadBasic for basic info only |
| list groups | `Group.Read.All` | `Group.Read.All` | Group information |
| list group members | `GroupMember.Read.All` | `Group.Read.All` | Group membership |
| list addresses | `Group.Read.All`, `User.Read.All`, `OrgContact.Read.All` | same (Del) | Expands a mail-enabled group. Members of a type the app cannot read come back without an email and are omitted (the count is shown in the result message) |
| resolve name | `User.Read` + `MailboxSettings.Read` | `User.Read.All` + `MailboxSettings.Read` | User lookup |
| **Reporting Actions** | | | |
| trace email | `ExchangeMessageTrace.Read.All` (App) | `ExchangeMessageTrace.Read.All` (Del) | Uses the Graph v1.0 message trace API; requires a one-time service principal (see note below) |
| **Settings Actions** | | | |
| oof check | `MailboxSettings.Read` | `MailboxSettings.Read` | Out-of-office status |
| get rule | `MailboxSettings.Read` | `MailboxSettings.Read` | Mail rules |
| list rules | `MailboxSettings.Read` | `MailboxSettings.Read` | Mail rules |
| disable rule | `MailboxSettings.ReadWrite` | `MailboxSettings.ReadWrite` | Modify mail rules |
| delete rule | `MailboxSettings.ReadWrite` | `MailboxSettings.ReadWrite` | Modify mail rules |
| **Polling** | | | |
| on poll | `Mail.ReadBasic` | `Mail.Read` | ReadBasic for basic polling |

**Legend**: App = Application permissions, Del = Delegated permissions

### Send Email Attachments

The **send email** action accepts a comma-separated list of Vault IDs. Files smaller than 3 MB are attached directly; files from 3 MB through 150 MB use a Microsoft Graph upload session. Each Vault ID is resolved from the executing container first and then from the global Vault.

Attachment use requires both `Mail.Send` and `Mail.ReadWrite`. Microsoft 365 tenant message-size limits still apply and may be lower than the connector's 150 MB per-file limit. See [Attach large files to Outlook messages](https://learn.microsoft.com/en-us/graph/outlook-large-attachments) for Microsoft Graph limits and permissions.

**Important Notes**:

- **Test Connectivity**: Always requires at least `User.Read.All` (App) or `User.Read` (Del)
- **Beta APIs**: Block/unblock sender actions use Microsoft Graph beta endpoints
- When you add the scope parameter, multiple scopes are passed as space-separated values. <br>For example: `https://graph.microsoft.com/User.Read https://graph.microsoft.com/Calendars.Read` <br>This means the scopes `User.Read` and `Calendars.Read` are being requested.

### Trace Email Setup (Graph Message Trace API)

The **trace email** action uses the Microsoft Graph message trace API (`GET /v1.0/admin/exchange/tracing/messageTraces`), which replaces the legacy Office 365 Reporting Web Service that the deprecated `office365` (EWS) app relied on. The legacy Reporting Web Service is being retired by Microsoft (starting April 6, 2026), so this action is Graph-native.

To use this action:

1. Add the `ExchangeMessageTrace.Read.All` **Application** permission to your app registration and grant admin consent.
1. Provision a one-time service principal in your tenant for Microsoft's message trace application (app ID `8bd644d1-64a1-4d4b-ae52-2e0cbf64e373`). This can be done via Microsoft Graph PowerShell (`New-MgServicePrincipal -BodyParameter @{ appId = "8bd644d1-64a1-4d4b-ae52-2e0cbf64e373" }`) or by POSTing to `https://graph.microsoft.com/v1.0/servicePrincipals` with body `{ "appId": "8bd644d1-64a1-4d4b-ae52-2e0cbf64e373" }`. Provisioning may take several hours to complete, during which the action can return `401 Unauthorized`.

Query constraints imposed by the API: results cover the last **90 days**, a single query cannot span more than **10 days**, the end date cannot be in the future, and if no date range is provided the API returns the last **48 hours**. The action returns at most 1000 results by default (`range` `0-999`); use `range` to page further. The result message says when more results are available, and when an empty result came from the default 48-hour window. The `internet_message_id` filter matches the ID with or without angle brackets. All supplied filters (including `from_ip`) are applied server-side by Graph.

The `status` parameter accepts one value from: `gettingStatus`, `pending`, `failed`, `delivered`, `expanded`, `quarantined`, `filteredAsSpam`, `unknownFutureValue`, `recalled` (case-insensitive). Any other value is rejected with a clear error listing the valid options. The action sends the `Prefer: include-unknown-enum-members` header so Graph returns newer status values such as `recalled` instead of `unknownFutureValue`.

The `sender address`, `recipient address` and `status` parameters accept a **single value**. Comma-separated lists, which the legacy office365 action accepted, are rejected with a clear error because the Graph message trace API does not support multi-value filters. Run the action once per value.

**Authentication:** trace email supports both application and delegated authentication. For delegated (OAuth) assets, add `https://graph.microsoft.com/ExchangeMessageTrace.Read.All` to the asset's **scope** field and grant consent. The one-time service principal above is required either way.

### List Addresses Notes

The **list addresses** action expands a mail-enabled group (distribution list, mail-enabled security group, or Microsoft 365 group) via Microsoft Graph (`/groups/{id}/members`, or `/groups/{id}/transitiveMembers` when `recursive` is set). Behavior differences from the legacy office365 (EWS) action:

- **Only mail-capable recipients are returned** — users (mailboxes), mail-enabled groups (nested distribution lists), and contacts. Directory objects that are not mail recipients (devices, service principals) are excluded, and members without an email address are omitted entirely. The `mail` field reflects the member's real email address only; the member's `userPrincipalName` is reported in its own field and never substituted for `mail`.
- **Distribution lists, mail-enabled security groups and Microsoft 365 groups are supported.** Without `recursive`, a nested Microsoft 365 group is reported with `mailboxType` `GroupMailbox` and other nested groups as `PublicDL`. With `recursive`, nested groups are expanded and only their members are returned; the nested groups themselves are not listed. Expanding a large Microsoft 365 group can return many members, including guest users that have an email address.
- **Dynamic distribution groups are not supported.** Graph resolves the input through `/groups` and only matches mail-enabled groups, so a dynamic distribution group, a mail-disabled security group, or an otherwise unresolvable list returns a clear "No mail-enabled group found" error. If the display name you provide matches more than one group, specify the exact email address or alias (mailNickname) to disambiguate.
- **The `impersonate_email` parameter is removed.** Microsoft Graph reads group membership with the app's own permissions, so impersonation is not needed. Remove this parameter from migrated playbooks.

### Migrating Playbooks from office365 (EWS)

Output data paths changed for the actions below. Update playbooks that reference the legacy paths.

**list addresses**

| Legacy office365 path | microsoft365 path |
|---|---|
| `action_result.data.*.t_EmailAddress` | `action_result.data.*.mail` |
| `action_result.data.*.t_Name` | `action_result.data.*.displayName` |
| `action_result.data.*.t_MailboxType` | `action_result.data.*.mailboxType` |
| `action_result.data.*.t_RoutingType` | Not returned |
| `action_result.parameter.impersonate_email` | Removed (parameter no longer exists) |
| `action_result.summary.total_entries` | `action_result.summary.total_entries` |
| (none) | `action_result.data.*.userPrincipalName`, `action_result.data.*.id`, `action_result.summary.members_omitted` |

**trace email** (legacy results were nested one level deeper, `data.*.*`)

| Legacy office365 path | microsoft365 path |
|---|---|
| `action_result.data.*.*.SenderAddress` | `action_result.data.*.senderAddress` |
| `action_result.data.*.*.RecipientAddress` | `action_result.data.*.recipientAddress` |
| `action_result.data.*.*.Subject` | `action_result.data.*.subject` |
| `action_result.data.*.*.Status` | `action_result.data.*.status` |
| `action_result.data.*.*.Received` | `action_result.data.*.receivedDateTime` |
| `action_result.data.*.*.FromIP` | `action_result.data.*.fromIP` |
| `action_result.data.*.*.ToIP` | `action_result.data.*.toIP` |
| `action_result.data.*.*.MessageId` | `action_result.data.*.messageId` |
| `action_result.data.*.*.MessageTraceId` | `action_result.data.*.id` |
| `action_result.data.*.*.Size` | `action_result.data.*.size` |
| `action_result.data.*.*.StartDate`, `EndDate`, `Index`, `Organization`, `__metadata.*` | Not returned |
| `action_result.summary.emails_found` | `action_result.summary.emails_found` |

## User Permissions Setup

To complete the authorization process, this app needs permission to view assets, which is not granted by default.

1. **Check Asset User**

   - Navigate to **Asset Settings > Advanced**
   - Note the user listed under **Select a user on behalf of which automated actions can be executed**
   - Default user is typically **automation**

1. **Create Asset Viewer Role**

   - Go to **Administration > User Management > Roles & Permissions > + ROLE**
   - **Name**: "Asset Viewer" (or similar)
   - **Users tab**: Add the user from step 1
   - **Permissions tab**: Grant **View Assets** privilege
   - Click **SAVE**

## Polling Configuration

Configure email ingestion with these parameters:

### Required Settings

- **email_address**: Ingest from the provided email address
- **folder**: Folder name/path or Office365 folder ID (required for ingestion)

### Optional Settings

- **get_folder_id**: Auto-retrieve folder ID for provided folder name (default: true)
- **first_run_max_emails**: Maximum containers for first poll (default: 1000)
- **max_containers**: Maximum containers for subsequent polls (default: 100)
- **extract_attachments**: Extract all the attachments included in emails
- **extract_urls**:Extracts the URLs present in the emails
- **extract_ips**: Extracts the IP addresses present in the emails
- **extract_domains**: Extract the domain names present in the emails
- **extract_hashes**: Extract the hashes present in the emails (MD5)
- **ingest_eml**: Fetch the EML file content for the 'item attachment' and ingest it into the vault
  - **Note**: This will only ingest the first level 'item attachment' as an EML file. The nested item attachments will not be ingested into the vault. If the extract_attachments flag is set to false, then the application will also skip the EML file ingestion regardless of this flag value.
- **extract_eml**: When polling is on and extract_eml is enabled, it will add the eml files of the
  root email in the vault
- **unwrap_jmr_reported_message**: When enabled, Enterprise Security polling uses the original
  email embedded in a Microsoft JMR report for email details, finding evidence, and threat
  analysis, while Reporter details identify the sender of the JMR wrapper. Only the original
  email and its attachments are submitted as evidence.

If extract_attachments is set to true, only fileAttachment will be ingested. If both ingest_eml and
extract_attachments are set to true, then both fileAttachment and itemAttachment will be ingested.

### Guidelines to provide folder parameter value

This is applicable to 'on poll', 'copy email', 'move email', and 'run query' actions.

- The **get_folder_id** parameter should be enabled only when you have specified folder
  name/folder path in the **folder** parameter.
- If you provide folder ID in the **folder** parameter and set **get_folder_id** parameter to
  true, it will throw an error of folder ID not found for given folder name (because the action
  considers folder parameter value as folder name/folder path).
- The **folder** parameter must be either a (case sensitive) well-known name (
  <https://docs.microsoft.com/en-us/graph/api/resources/mailfolder?view=graph-rest-1.0> ) or the
  internal o365 folder ID.
- The folder parameter supports nested folder paths. To specify the complete folder path using the
  **'/'** (forward slash) as the separator.\
  e.g. to specify a folder named *phishing* which is nested within (is a child of) *Inbox* , set
  the value as **Inbox/phishing** . If a folder name has a literal forward slash('/') in the name
  escape it with a backslash('\\\\') to differentiate.

## Important Notes

### Authentication Behavior

- **Automatic** authentication tries OAuth first, then falls back to CBA
- OAuth workflow takes priority over CBA when both are configured
- System doesn't auto-switch from OAuth to CBA on secret expiration (except in specific conditions)

### Admin Access Required Parameter

- In most cases, **Admin Access Required** should remain checked for email use cases
- Uncheck only for single-user calendar integration scenarios
- When unchecked, allows non-admin users to provide access to specific accounts
- This functionality ONLY works with **list events** action
- When unchecked, the **Access Scope** parameter must be configured, Additional
  information on scope can be found
  [here.](https://docs.microsoft.com/en-us/azure/active-directory/develop/v2-permissions-and-consent#openid-connect-scopes)

### Scope Requirements

- **Admin Access Required** unchecked requires **scope** parameter configuration
- All actions execute according to provided scopes in the **scope** parameter
- Actions will throw appropriate errors if required scope permissions are not provided
- Default scope works for calendar events: `https://graph.microsoft.com/Calendars.Read https://graph.microsoft.com/User.Read`

### API Limitations

- Unicode values in run_query subject/body parameters may fail if results exceed 999 items
- Use more specific search criteria to reduce result count when encountering Unicode issues

### Security

- Sensitive values are stored encrypted in the state file

## State File Permissions

**Path**: `/opt/phantom/local_data/app_states/<appid>/<asset_id>_state.json`

**Required Permissions**:

- File rights: `rw-rw-r--` (664)
- File owner: Splunk SOAR user
- The SOAR user must have read and write access

## Increase the maximum limit for ingestion

The steps are as follows:

\# Edit nginx configuration <br>
`sudo nano /opt/phantom/usr/nginx/conf/conf.d/phantom-nginx-server.conf`

\# Modify client_max_body_size value and save <br>
`client_max_body_size 100M;`

\# Reload nginx <br>
`service nginx reload`

\# or try restarting the nginx server from SOAR platform: Go to Administrator->System Health-> System Health then restart the nginx server.

## Port Details

The app uses HTTP/ HTTPS protocol for communicating with the Office365 server. Below are the default
ports used by the Splunk SOAR Connector.

| Service Name | Transport Protocol | Port |
|--------------|--------------------|------|
| http | tcp | 80 |
| https | tcp | 443 |

## Microsoft Documentation References

### Core Documentation

- [Microsoft Graph Overview](https://learn.microsoft.com/en-us/graph/overview)
- [Microsoft Graph Permissions Reference](https://learn.microsoft.com/en-us/graph/permissions-reference)
- [Microsoft Graph API Reference](https://learn.microsoft.com/en-us/graph/api/overview)

### Authentication

- [Application Authentication with Certificates](https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials)
- [Overview of Permissions and Consent](https://learn.microsoft.com/en-us/entra/identity-platform/permissions-consent-overview)
- [Grant Admin Consent to Applications](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/grant-admin-consent)

### APIs

- [Outlook Mail API](https://learn.microsoft.com/en-us/graph/api/resources/mail-api-overview)
- [Outlook Calendar API](https://learn.microsoft.com/en-us/graph/api/resources/calendar)

## Asset Configuration Fields

This section explains each configuration field in user-friendly terms.

### Authentication Settings

#### **Tenant** (Required)

- Your organization's Azure AD identifier (GUID format)
- Find in: Azure Portal → Azure Active Directory → Overview → Tenant ID

#### **Application ID** (Required)

- Your registered app's unique identifier in Azure AD (GUID format)
- Find in: Azure Portal → App registrations → [Your App] → Overview

#### **Authentication Type** (Required)

- **OAuth**: Uses client secret (easier setup)
- **CBA**: Uses digital certificate (more secure for production)
- **Automatic**: Tries OAuth first, falls back to CBA

#### **Application Secret** (Required for OAuth)

- Password-like credential for your app (save immediately - cannot retrieve later)
- Find in: Azure Portal → App registrations → [Your App] → Certificates & secrets

#### **Certificate Thumbprint** (Required for CBA)

- Unique fingerprint of your uploaded certificate (hexadecimal string)
- Find in: Azure Portal → App registrations → [Your App] → Certificates & secrets

#### **Certificate Private Key (.PEM)** (Required for CBA)

- Private key matching your uploaded certificate (PEM format, keep secure)

### Access Control Settings

#### **Admin Access Required** (Optional, Default: Checked)

- **Checked**: Application permissions (organization-wide access for automation)
- **Unchecked**: Delegated permissions (user-specific access for single-user scenarios)

#### **Admin Consent Already Provided** (Optional, Default: Unchecked)

- Check after completing admin consent process in Azure AD
- Required when using Certificate Based Authentication

#### **Access Scope** (Required when Admin Access is unchecked)

- Space-separated permission URLs for delegated permissions
- Examples: `https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/User.Read`

### Email Polling Settings

#### **Email Address of the User** (Required for On Poll)

- Mailbox to monitor for new emails (e.g., `security@company.com`)

#### **Mailbox Folder** (Optional for On Poll)

- Specific folder to monitor (default: `Inbox`)
- Examples: `SentItems`, `Inbox/Security Alerts`, or folder ID

#### **Retrieve Folder ID Automatically** (Optional, Default: Checked)

- Converts folder names to Office 365 folder IDs for better performance

### Polling Volume Settings

#### **Maximum Containers for First Scheduled Polling** (Optional, Default: 1000)

- Number of emails to ingest during first poll

#### **Maximum Containers for Scheduled Polling** (Optional, Default: 100)

- Number of emails to ingest during each subsequent poll

### Data Extraction Settings

#### **Extract Attachments** - Downloads and stores email attachments in SOAR vault for malware analysis and forensic investigations

#### **Extract Domains** - Finds and creates domain artifacts from email content for DNS-based threat intelligence

#### **Extract EML** - Saves the main email as an EML file in vault to preserve original email format

#### **Unwrap Microsoft JMR Reported Messages for Enterprise Security** - Uses the original message embedded in a Microsoft JMR report, plus its attachments, for ES email details, finding evidence, and threat analysis. Reporter details identify the sender of the JMR wrapper. This affects only ES polling and is disabled by default.

#### **Extract Hashes** - Finds and creates MD5 hash artifacts from email content for malware identification

#### **Extract IPs** - Finds and creates IP address artifacts from email content for network threat analysis

#### **Extract URLs** - Finds and creates URL artifacts from email content for threat intelligence and phishing analysis

#### **Ingest EML** - Saves attached emails (item attachments) as EML files in vault (requires Extract Attachments enabled)

## ES Polling Setup Diagnostics

With Splunk SOAR SDK 7.3.0 or newer, setup failures report
`reason=authentication` for rejected credentials or authorization, and
`reason=mailbox` for a missing or inaccessible mailbox/folder. The run remains
failed even if no findings were produced. Server response bodies, credentials,
and mailbox names are omitted. Network failures are not labeled as bad credentials.
