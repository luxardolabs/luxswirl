# LuxSwirl Quick Start Guide

This guide walks you through deploying LuxSwirl with Docker Compose and creating your first health check.

______________________________________________________________________

## Prerequisites

**Required**:

- Git, and Docker with Compose 2.24 or later
- 2 GB RAM minimum
- 10 GB disk space

**Optional**:

- Domain name (for production deployment)
- SMTP server (for email notifications)

**Check your Docker version**:

```bash
docker --version
# Expected: Docker version 20.10.0 or higher

docker compose version
# Expected: Docker Compose version 2.24.0 or higher
```

______________________________________________________________________

## Step 1: Install

```bash
git clone https://github.com/luxardolabs/luxswirl.git
cd luxswirl
./setup.sh luxswirl.example.com
```

Give the name you will open LuxSwirl at. With no name it installs for this machine alone, at `https://localhost:9000`.

It ends like this:

```
LuxSwirl is running: https://luxswirl.example.com:9000
Its certificate is self-signed, so your browser warns once. ...
Open it and create your admin account with this one-time setup token: ...
```

**What it did**: wrote `.env` with generated secrets (keep that file), made a certificate, created the database, and started three containers. `docker compose ps` lists them; `docker compose logs luxswirl_server` shows the server's log.

______________________________________________________________________

## Step 2: Create the Admin Account

There are **no default credentials**. Open the printed address, accept the browser's warning about the self-signed certificate ([use your own](../guides/nginx-ssl.md#your-own-certificate)), paste the setup token, choose a username and password, and sign in.

Lost the token? `docker compose exec luxswirl_server sh -c 'cat /tmp/admin-setup-token; echo'` prints it, until the account is created.

______________________________________________________________________

## Step 3: Start the Agent

The agent runs the checks. It joins with a **registration key**:

1. **Settings → Registration Keys → Create Key**, and copy it.
1. Start the agent that comes with the server:
   ```bash
   ./setup.sh agent <registration key>
   ```
1. On the **Agents** page, **Approve** `docker-agent`.

**Verify the agent connected**: navigate to the **Agents** page (sidebar).

**Expected state**:

- **Agent**: `docker-agent` (the bundled agent's `LUXSWIRL_AGENT_ID`)
- **Status**: 🟢 Online (green indicator)
- **Last Seen**: \<10 seconds ago
- **Checks**: 0 (no checks created yet)

**If agent shows as offline**:

1. Check agent logs: `docker compose logs luxswirl_agent`
1. Look for connection errors or authentication failures (a bad/expired `LUXSWIRL_AUTH_KEY` is the most common cause)
1. Verify the server is up: `docker compose ps`

______________________________________________________________________

## Step 4: Create Your First Check

Let's create a simple HTTP check to monitor a public API.

### Via the Web UI

1. **Navigate to Checks** (sidebar → Checks)
1. Click **"Create Check"** button
1. Fill in the form:

**Basic Settings**:

- **Agent**: Select `docker-agent` (or your agent's name)
- **Display Name**: `GitHub API Health`
- **Check Type**: `HTTP`

**HTTP Settings**:

- **Target URL**: `https://api.github.com/zen`
- **Expected Status Code**: `200`
- **Timeout**: `30` seconds
- **Interval**: `60` seconds

**Advanced** (optional, leave defaults):

- **HTTP Method**: GET
- **Verify SSL**: Yes

4. Click **"Save"**

**Expected result**:

- Check created successfully
- Redirected to check detail page
- First result appears within 60 seconds

To add many checks at once, upload a JSON file with the agent card's **Import / Export** button on the **Agents** page (see [Import / Export](../user-guide/import-export.md)).

______________________________________________________________________

## Step 5: View Check Results

After creating the check, wait 60 seconds for the first result.

### Dashboard View

1. Navigate to **Dashboard** (sidebar → Dashboard)
1. You should see:
   - **Summary stats**: 1 total check, 1 healthy, 0 down
   - **Check row**: GitHub API Health with 🟢 green status indicator
   - **Latest result**: "200 OK" with latency (e.g., 145ms)

### Check Detail Panel

1. Click on the **GitHub API Health** check row
1. Side panel opens with:
   - **Current status**: Success, 200ms latency
   - **30-minute status bar**: Visual timeline showing recent health
   - **Statistics**: Current response time, average, uptime %
   - **Performance chart**: Latency over last 4 hours
   - **Recent events**: Log of status changes

**What to look for**:

- 🟢 Green status indicator = check passing
- 🔴 Red status indicator = check failing
- Latency chart shows response times trending over time
- Uptime % should be near 100% (GitHub API is very reliable)

______________________________________________________________________

## Step 6: Create More Checks (Examples)

### Example 1: Ping Check (ICMP)

**Use case**: Monitor server reachability (network-level health)

```
Check Type: ping
Target: 8.8.8.8 (Google DNS)
Interval: 60 seconds
Timeout: 10 seconds
```

**Expected result**: \<50ms latency for most locations

### Example 2: JSON API Check

**Use case**: Validate API response contains expected data

```
Check Type: json
Target: https://api.github.com/repos/luxardolabs/luxswirl
Interval: 300 seconds (5 minutes)
JSONata Query: name
Expected Value: luxswirl
```

**What this does**: Fetches GitHub repo info, extracts `name` field, validates it equals "luxswirl"

### Example 3: TCP Port Check

**Use case**: Monitor database port availability

```
Check Type: tcp
Target: database.example.com:5432 (PostgreSQL)
Interval: 60 seconds
Timeout: 5 seconds
```

**Expected result**: Port open = success, port closed = failure

### Example 4: DNS Check

**Use case**: Monitor DNS resolution and propagation

```
Check Type: dns
Target: example.com
Record Type: A
Expected Value: (optional — an IP the domain should resolve to)
Interval: 300 seconds
```

**What this does**: Queries DNS for A record, validates IP address matches expected value

______________________________________________________________________

## Step 7: Set Up Notifications (Optional)

A provider says where to send, and an alert says when. A new provider's form offers the alerts to start with, so one form sets up both.

### Email Notifications

1. Navigate to **Settings → Notifications**
1. Click **"Add Notification Provider"**
1. Select **"Email (SMTP)"**
1. Configure SMTP settings:

```
Provider Name: Gmail SMTP
SMTP Host: smtp.gmail.com
SMTP Port: 587
Username: your-email@gmail.com
Password: your-app-password (not your Gmail password)
From Address: alerts@example.com
To Address: ops-team@example.com
Use TLS: Yes
```

5. Leave the alerts under **"Tell me through this when something is wrong"** ticked: a check down, an agent offline, a silent check, an expiring certificate, and LuxSwirl itself
1. Click **"Add Provider"**, then **"Test"** on its card (sends a test email)

**Alerting**, in the sidebar, then says whether anybody would be told of an outage. See [Alerting](../user-guide/alerting.md).

**Google/Gmail users**: Use App Passwords (https://myaccount.google.com/apppasswords), not your regular password.

### Webhook Notifications

**Use case**: Send alerts to a custom endpoint or an automation tool

```
Friendly Name: Incident Webhook
Post URL: https://hooks.example.com/luxswirl
Request Body: Preset - application/json
```

The payload is LuxSwirl's own JSON. Slack and Discord take only theirs, so they need a relay between: see [Notifications](../user-guide/notifications.md#webhook-http-post).

______________________________________________________________________

## Step 8: Create a Public Status Page (Optional)

Share service health with customers.

1. Navigate to **Status Pages**
1. Click **"Create Status Page"**
1. Configure:

```
Page Name: Public Services Status
URL Slug: public
Description: Real-time status of our production services
```

4. **Add checks to display**:

   - Select "GitHub API Health" check
   - (Add more checks as you create them)

1. **Customize branding** (optional):

   - Upload logo
   - Set brand color (hex code)

1. Click **"Save"**

**Access status page**:

```
https://luxswirl.example.com:9000/status/public
```

**Share with users**: Add link to your website footer or help center

**Production tip**: Use reverse proxy (nginx, Cloudflare) to serve status page at custom domain (e.g., `status.example.com`)

______________________________________________________________________

## Step 9: Add More Agents (Optional)

Deploy agents in different regions or networks.

### Why Multiple Agents?

- **Geographic distribution**: Monitor from US, EU, Asia simultaneously
- **Network isolation**: Agent inside private network monitors internal services
- **Load distribution**: Spread 1,000 checks across 10 agents (100 each)

### Deploy Additional Agent

1. **Create a registration key**:

   - Navigate to **Settings → Registration Keys**
   - Click **Create Key** and copy it (used as `LUXSWIRL_AUTH_KEY`)

1. **Deploy agent on another server**:

```bash
# On remote server. LUXSWIRL_SERVER_URL is the server's address, with no path.
docker run -d \
  --name luxswirl-agent-us-east \
  --restart unless-stopped \
  -e LUXSWIRL_AGENT_ID=us-east-agent \
  -e LUXSWIRL_SERVER_URL=https://server.example.com:9000 \
  -e LUXSWIRL_AUTH_KEY=your_registration_key_here \
  -v luxswirl_agent_data:/app/data \
  ghcr.io/luxardolabs/luxswirl-agent:2027.01.2
```

3. **Verify connection**:

   - Web UI → Agents
   - `us-east-agent` (its `LUXSWIRL_AGENT_ID`) should show as 🟢 Online

1. **Assign checks**:

   - Create checks and select `us-east-agent` from agent dropdown
   - Or move existing checks via edit form

______________________________________________________________________

## Common Next Steps

After completing the quick start, explore these features:

### 1. Database Health Monitoring

- Navigate to **Settings → Database Health**
- Enable compression (80-90% storage savings)
- Set retention policy (auto-delete old data after 90 days)
- Monitor growth trends

### 2. Import/Export Configuration

- **Export**: Agents → [Agent] → Import/Export → Download JSON
- **Edit**: Modify JSON in text editor (bulk changes)
- **Import**: Upload JSON to create/update checks
- **Use case**: Backup, migration, templates, version control

### 3. User Management

- Navigate to **Settings → Users**
- Create additional users with limited permissions
- Assign roles: Admin (full access), Editor (manage checks and agents), or Viewer (read-only)

### 4. Alert Rules

- Navigate to **Settings → Alerts**
- Create alert rules (when to send notifications)
- Configure de-duplication (avoid alert spam)
- Set up snooze controls (maintenance windows)

### 5. Advanced Checks

- **MySQL/PostgreSQL**: Monitor database query performance
- **Synthetic checks**: Browser automation with Playwright (admin only)

### 6. Background Jobs

Jobs are one-time tasks dispatched to an agent that return structured results — distinct from checks, which run continuously on an interval. Two ship today:

- **Network Scan**: scan a subnet (CIDR, up to /16) to discover active hosts and their open ports — a quick way to find new monitoring targets.
- **Network Discovery**: enumerate an agent's network interfaces and local network details.

Run them from the **Jobs** page in the sidebar. See the [Jobs guide](../user-guide/jobs.md) for parameters, the status lifecycle, and result formats.

______________________________________________________________________

## Troubleshooting

### Agent Won't Connect

**Symptom**: Agent shows as offline in web UI

**Check**:

1. Verify the server is up: `docker compose ps`
1. Check agent logs: `docker compose logs luxswirl_agent`
1. Look for authentication errors (usually a missing or invalid `LUXSWIRL_AUTH_KEY`) or network issues

**Fix**:

```bash
# Most failures are a bad/expired registration key. Create a fresh one in
# Settings → Registration Keys, then:
./setup.sh agent <registration key>
```

### Check Always Failing

**Symptom**: Check shows 🔴 red status, error message

**Common causes**:

1. **Timeout too short**: Increase timeout (30s → 60s)
1. **Target unreachable**: Verify target URL/IP is correct
1. **SSL certificate issues**: Disable SSL verification (testing only)
1. **Firewall blocking**: Ensure agent can reach target

**Debug**:

```bash
# Test from agent container
docker exec luxswirl_agent curl -v https://api.github.com/zen

# Check agent logs
docker compose logs luxswirl_agent | grep "GitHub API"
```

### Database Growing Too Fast

**Symptom**: Disk space alerts, database >100 GB

**Fix**:

1. Enable compression: Settings → Database Health → Compress after 7 days
1. Set retention: Settings → Database Health → Retention period 90 days
1. Reduce check frequency: Edit checks, increase interval (60s → 120s)

See [Database Health](../user-guide/database-health.md#retention-policies) for what each policy does

### Web UI Slow

**Symptom**: Dashboard takes >5 seconds to load

**Fix**:

1. Enable database compression (faster queries)
1. Reduce time range (4h instead of 7d)
1. Increase database RAM (better caching)

See [Database Health guide](../user-guide/database-health.md) for optimization tips

______________________________________________________________________

## Production Deployment

The same install runs in production. See:

- **[Installation](../deployment/installation.md)** - Options, backups and upgrades
- **[Certificates and reverse proxies](../guides/nginx-ssl.md)**
- **[SECURITY.md](../../SECURITY.md)** - Security hardening checklist

**Key differences** (quick start vs production):

- **Certificate**: Use [your own](../guides/nginx-ssl.md), which agents on other machines need
- **Authentication**: Strong passwords, agent and registration key rotation, 2FA (not currently supported)
- **Database**: `./backup.sh` every night
- **Monitoring**: Monitor LuxSwirl itself (Prometheus metrics)
- **High availability**: Load balancer + multiple servers

______________________________________________________________________

## Next Steps

**Documentation**:

- [User Guide](../user-guide/) - Complete feature documentation
- [FAQ](../user-guide/faq.md) - Frequently asked questions
- The agent protocol is documented at `/docs` on a running server (Swagger UI, outside production)

**Community**:

- GitHub Issues: https://github.com/luxardolabs/luxswirl/issues
- GitHub Discussions: https://github.com/luxardolabs/luxswirl/discussions

**Contributing**:

- [CONTRIBUTING.md](../../CONTRIBUTING.md) - How to contribute

______________________________________________________________________

## Summary

**What you accomplished**:

- ✅ Deployed LuxSwirl with Docker Compose
- ✅ Created first HTTP check (GitHub API)
- ✅ Viewed results in dashboard
- ✅ Explored check detail panel
- ✅ (Optional) Set up email notifications
- ✅ (Optional) Created public status page
- ✅ (Optional) Deployed additional agent

**You now have** a working deployment: the server and dashboard, an agent reporting results, and your first check running. From here, add more checks, set up notifications and alerts, and deploy additional agents where you need them.

______________________________________________________________________
