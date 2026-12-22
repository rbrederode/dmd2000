# Internet access

This guide explains how to make the DMD2000 browser console available over the
internet through an authenticated tunnel. It covers routes, application access
policies, the console origin setting, and optional webhook and SSH access.

Run project commands from the repository root with the DMD Python environment
active. Hostnames below are examples; replace them with your deployment's names.
No personal account details, credential values or tunnel identifiers are needed
in this guide.

## How the connection works

A tunnel connector on the WEB host establishes an outbound connection to the
tunnel service. A public route forwards requests through that connection to a
local listener. This arrangement can work through mobile internet tethering
without a public host IP or router port forwarding.

Keep the host awake, connected to the internet, and running both WEB and the
tunnel connector while remote access is needed. Its observation-network
connection can remain separate from its internet connection.

| Purpose | Example public hostname | Destination protocol | Local destination |
|---|---|---|---|
| Browser console, designer, OST and OPT | `console.example.com` | HTTP | `127.0.0.1:8765` |
| Webhook and machine API, if required | `webhook.example.com` | HTTP | `127.0.0.1:8000` |
| Host SSH, optional | `ssh.example.com` | SSH | `127.0.0.1:22` |

WEB serves both ports 8000 and 8765. Port 8000 does not serve the browser
console, and no separate console process is needed. Browser-facing URLs use
**HTTPS**, while the local console destination uses **HTTP**. An SSH destination
uses **SSH**, even when accessed through a browser terminal.

Three settings work together:

- A **route** maps a public hostname to a destination service.
- An **application policy** decides which authenticated users may reach it.
- **DMD2000 accounts** enforce console login and viewer/operator/admin roles.
  Machine API calls use DMD2000 token/HMAC authentication instead.

## 1. Configure WEB's public console origin

The console allows localhost access by default. To accept a public hostname,
configure its exact HTTPS origin in the WEB launch entry:

```json
"env": {
    "DMD_UI_PUBLIC_ORIGIN": "https://console.example.com"
}
```

The [distribution launch definition](../src/config/distribution/LaunchConfig.json)
already supplies the deployed console origin. Check its value against your
actual public hostname; the example above does not replace that setting.
For another profile, add the setting to that profile's **web001** entry.
Direct module launches can instead use
`--ui_public_origin https://console.example.com`.

The origin contains the scheme and hostname, with a port if required, but no
application path. Use the same origin in WEB, the public route and the access
application. Stop the existing WEB process before restarting it:

```bash
./launch --profile distribution web001
```

A tunnel route update or TM resync does not apply a changed WEB startup setting.
The listener remains bound to `127.0.0.1`. Requests for the configured public
hostname must arrive from a loopback peer and receive HTTPS origin handling
and Secure cookies. Account login, roles and CSRF protection remain enforced.
Preserve the public Host header: rewriting only that header to localhost causes
browser mutations to have a different Origin.

Configure the profile's normal `WEBHOOK_SECRET` in the environment used by the
launched process. The local profile can generate a persistent secret; other
profiles require an explicit secret. Do not commit secret values in launch
files. See [WEB configuration and authentication](web_api.md).

Create the first DMD2000 administrator once, if needed:

```bash
PYTHONPATH=src python -m web.users create --username admin --role admin
```

Passwords are prompted interactively. If WEB uses `--ui_state_dir` or
`DMD_UI_STATE_DIR`, use the same directory with the account CLI's `--state-dir`.
There is no default account or password.

Before configuring internet access:

- Open <http://127.0.0.1:8765/login> and verify console login.
- Run `curl --fail http://127.0.0.1:8000/health` to check the API listener.
- Start TM and the other applications needed for live telescope operations.
  A working login page alone does not confirm connectivity to them.

## 2. Select a tunnel and its configuration source

Use a tunnel service that supports your domain, HTTPS browser access and
application access policies. Install its connector on the same host as WEB
and follow its setup instructions. Reuse an existing tunnel when appropriate;
a single tunnel can carry several hostname routes.

Check whether the running connector receives its routes from a central
management interface or from a local configuration file:

| Management mode | Where to change routes |
|---|---|
| Centrally managed | The tunnel's management interface |
| Locally managed | The configuration file actually loaded by the connector |

Editing a local file does not update centrally managed routes. A central
configuration can override local settings even when the connector reads its
credentials from a local file. Inspect the applied configuration and connector
logs when determining which routes are active.

The deployment discussed here uses centrally managed routes. Make its route
changes in the tunnel management interface. The connector's healthy status
confirms its connection to the tunnel service, not that every destination
application is reachable.

## 3. Create the console application and policy

Before publishing the console route, create an access application protecting
the entire console hostname:

| Application field | Example value |
|---|---|
| Name | `DMD2000 console` |
| Public hostname | `console.example.com` |
| Path restriction | None; protect the entire hostname |
| Browser-rendered SSH/RDP/VNC | Disabled |

Create or reuse an Allow policy and attach it to that application. Restrict it
to the intended authenticated identities, such as an explicit list of approved
email addresses. Configure a supported identity provider or email-code login
method; do not assume that creating a policy enables a login method.

Use a default-deny policy model: only users matching an Allow rule receive
access. Confirm the policy is attached to the application and test that an
unapproved identity cannot enter. Choose a suitable session duration and
configure additional authentication requirements as needed.

This gateway login does not replace the DMD2000 account login. Both are
required for the browser console.

## 4. Publish and test the console route

In the tunnel's route configuration, add a published application route:

| Route field | Example value |
|---|---|
| Public hostname | `console.example.com` |
| Path restriction | None |
| Destination protocol | HTTP |
| Destination address | `127.0.0.1:8765` |

Ensure the public hostname's DNS points to the tunnel as required by the
service. A DNS record alone does not define the destination route, and an
application access policy alone does not create it either.

Open `https://console.example.com`, authenticate at the access gateway, then
sign in to DMD2000. Test a permitted operation as well as the login page so
that session and CSRF handling are exercised. Preserve the request's public
Host header and forward it only to the loopback console listener.

Centrally managed route changes are normally applied to the running connector.
For local configuration changes, follow the connector's reload or restart
procedure. Restart WEB separately if its allowed origin changed.

### Optional webhook and machine API route

Map `webhook.example.com` to **HTTP → `127.0.0.1:8000`**. Older deployment
configuration may reference port 5001, which is not the current WEB API port.

Retain DMD2000 token/HMAC authentication. An interactive gateway login can
break unattended webhook clients. If an application policy protects this
hostname, use a suitable machine-authentication policy and configure each
client to satisfy it as well as DMD2000 authentication. See
[the API guide](web_api.md) for payloads and `X-Webhook-Token` usage.

## 5. Optional SSH access

Enable the operating system's SSH service and allow only the required local
accounts. On macOS this is **System Settings → General → Sharing → Remote
Login**. Check the local listener:

```bash
nc -vz 127.0.0.1 22
```

Create a separate access application for `ssh.example.com`, attach the
appropriate user policy, and add a route to **SSH → `127.0.0.1:22`**. Port 22
speaks SSH; an HTTPS destination on that port will not work.

If the tunnel service supports a browser terminal, enable SSH browser rendering
on this application. Keep browser terminal rendering disabled for the normal
console application on port 8765.

For a native SSH client, follow the tunnel service's client connection method.
A published SSH hostname may require a client connector, proxy command or
private-network client rather than accept ordinary public TCP connections.
Gateway authentication and host SSH authentication are separate from DMD2000
console login.

## Operating the tunnel and viewing logs

For normal operation, run one managed connector instance on the WEB host.
Additional replicas should be intentional and use consistent routes. Accidental
instances with different configurations can produce inconsistent results.

Use the connector's service manager to start, stop or restart it. Killing a
process may cause an automatic restart if its background service has a
keep-alive policy. Before running a connector interactively for diagnosis,
stop or unload its background service; restore that service after stopping
the interactive instance.

Record the following in your private operational notes rather than committing
machine-specific values to project documentation:

- Service name and service-manager scope.
- Executable and active configuration source.
- Standard output and error log paths.
- Credential storage location, without copying credential contents.

On macOS, inspect the installed service plist's `Label`, `ProgramArguments`,
`StandardOutPath`, `StandardErrorPath` and `KeepAlive`. Do not assume the
service name or paths match a default installation.

View the actual log file while reproducing an error; for example, replace the
placeholder below with its configured path:

```bash
tail -n 50 -F /path/to/tunnel.error.log
```

A tunnel management interface may also provide live logs. Background process
output does not remain visible in the terminal used to start its service.
Check logs for connection registration, applied routes, and destination errors.
Avoid publishing logs containing tokens, credentials or account identifiers.

## Troubleshooting

| Symptom | Check or correction |
|---|---|
| `Forbidden: This service only accepts localhost requests` | The route reached the console. Set WEB's exact public origin, restart WEB and confirm the intended launch profile is running. |
| `Cross-origin requests are not accepted` or CSRF failure | Preserve the public Host header, use the configured HTTPS origin and reload the login page. Keep CSRF enabled. |
| `Unable to connect to origin` | Check the active route, destination protocol and local port. The console needs HTTP/8765; SSH needs SSH/22. |
| Tunnel is healthy but a destination fails | Test that destination locally. Tunnel connectivity does not establish application availability. |
| Local configuration changes have no effect | Check whether central configuration overrides the local file, and which file the running process loads. |
| Inconsistent results after starting another connector | Inspect running instances and registered replicas. Stop unintended instances and keep the intended managed service. |
| Console hostname opens API errors or a 404 | Route it to 8765, not 8000, and confirm both DNS and the destination route. |
| Gateway login succeeds but DMD2000 login fails | Check the separate DMD2000 account, password, status and UI state directory. |
| Approved user cannot authenticate | Check the application-policy attachment, exact identity rule and enabled login method. |
| Webhook clients receive an HTML login page | Check whether an interactive login policy is protecting the machine API hostname. |
| Logs disappear when running as a service | Read the configured output/error files or the tunnel's live logs. |

Use HTTP tools for HTTP listeners and an SSH-aware or TCP check for SSH. Keep
the public hostname, route, access application and WEB public-origin setting
consistent when changing a deployment.
