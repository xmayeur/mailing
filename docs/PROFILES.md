# Email Profiles Configuration Guide

## Overview

Email profiles manage SMTP configuration, styling, and filtering for email campaigns.

## Profile Structure

Each top-level key in `config.yml` is a profile name. The command line reads `~/.config/sendMail.yml` by
default (`-cfg` picks another file); `src/config.yml` in the repository is a reference copy, so add new keys
to the file you actually use:

```yaml
artscroises:
  default_documents_path: ""
  MAILCONFIG: "artscroisesmailing"       # Secrets Manager key for SMTP credentials
  SHEETID: "artscroisesDBmembreID"       # Google Sheets id secret (optional)
  SA: "artscroisesServiceAccount"        # Google service account secret (optional)
  domain: "artscroises.be"
  styles: "./css/styles.css"             # Profile styling template (optional)
  max_mails_per_hour: 100                # Max emails per hour
  max_addr_per_mail: 50                  # Max recipients per mail batch
  pause: 3                               # Pause between batches (seconds)
  default_message: "Default newsletter content"
  filter:                                # Subscriber filter (optional)
    status: "is active"
  filter_test:                           # Test-mode filter (optional)
    email: "is john.doe@example.com"
```

## Vault Configuration

### Setup

1. Store SMTP credentials in Secrets Manager (vault):
   ```bash
   vault write secret/artscroises \
     smtp_host=smtp.artscroises.com \
     smtp_port=587 \
     username=artscroises_user \
     password=artscroises_password \
     sender=mailing@artscroises.be \
     sendername="Arts Croisés asbl"
   ```

2. Reference vault key in profile config:
   ```yaml
   artscroises:
     MAILCONFIG: "artscroises"
   ```

### Required SMTP Fields

The vault key must contain at minimum:
- `smtp_host`: SMTP server hostname
- `smtp_port`: SMTP server port (typically 587 for TLS)
- `username`: SMTP authentication username
- `password`: SMTP authentication password

Optional fields (used when present):
- `imap_host`: IMAP server hostname
- `imap_port`: IMAP server port
- `sender`: Email address to use as sender
- `sendername`: Display name for sender
- `sent_folder`: Name of sent items folder (default: "sent")
- `max_mails_per_hour`: Rate limit
- `max_addr_per_mail`: Batch size limit
- `pause`: Pause between batches (seconds)

### Error Handling

If vault key is missing or invalid:
- **Specific error**: Message includes profile name and vault key
- **No fallback**: System fails immediately (security-critical)
- **User action**: Check vault configuration or choose different profile

## Templates (Optional)

Profile styling template HTML file:

```html
<!DOCTYPE html>
<html>
<head>
  <style>
    .profile-artscroises {
      font-family: Arial, sans-serif;
      color: #333;
      background: #f5f5f5;
    }
  </style>
</head>
<body class="profile-artscroises">
  <!-- Your template content -->
</body>
</html>
```

Editor loads template file to apply profile styling when opening newsletters.

## Filters (Optional)

### Save Filter to Profile

```python
from src.filter_persistence import FilterPersistence

config = profile_config
persistence = FilterPersistence(config)

# Save filter criteria
criteria = {"status": "active", "domain": "example.com"}
persistence.save_filter(criteria)

# Filter persists in config.yml and restores on next session
```

### Load Saved Filter

```python
filters = persistence.load_filters()
if filters:
    schema_columns = ["name", "email", "status", "domain"]
    applied = persistence.apply_filter(filters["criteria"], schema_columns)
```

### Clear Filters

```python
persistence.clear_filters()
```

## Deliverability (Optional)

These keys help mail reach the inbox instead of the spam folder:

```yaml
artscroises:
  unsubscribe_url: "https://artscroises.be/desinscription"  # https link: enables one-click unsubscribe (RFC 8058)
  unsubscribe_footer: >-                                    # HTML added at the bottom of every mail
    Vous recevez ce message car vous êtes membre d'Arts Croisés.
    <a href="${unsubscribe_url}">Se désinscrire</a>
  list_id: '"Arts Croisés" <newsletter.artscroises.be>'     # default: "<sendername>" <profile.sender-domain>
  dkim_selector: "ovhemp1172297-selector1"                  # lets --spam-check verify the real DKIM key
```

- `unsubscribe_url`: without it, the `List-Unsubscribe` header only has a mailto link and
  no one-click header is sent.
- `unsubscribe_footer`: `${unsubscribe_url}` becomes `unsubscribe_url`, or the mailto link when
  there is none; `${unsubscribe_mailto}` is always the mailto link. The footer also appears in the
  plain-text version. Without this key, no footer is added.
- Every mail gets a `List-Id` header; set `list_id` only to override the generated one.

### Spam check before sending

```bash
python src/sendMail.py --profile artscroises --spam-check -x data/newsletter.html   # report only
python src/sendMail.py --profile artscroises --spam-check data/newsletter.html      # send unless a check fails
```

The report covers SPF, DKIM and DMARC records, headers, size and attachments, image/text balance,
a visible unsubscribe line, links, and a SpamAssassin score. `--force` sends despite failures.
SpamAssassin runs through `spamc` on the PATH, or a running Docker container named `spamd`;
`--spam-remote` uses Postmark's free hosted SpamAssassin instead (it sends the mail content to Postmark).
See the README's [Deliverability and Spam Check](../README.md#deliverability-and-spam-check) section for the
Docker command and for how to read the report.

## Usage Examples

### Send Email via Artscroises Profile

```bash
python src/sendMail.py --profile artscroises -s "Newsletter" newsletter.html
```

### Edit Newsletter with Profile Styling

```bash
python src/editor.py newsletter.md
# Editor loads artscroises profile styling automatically
```

### Profile Selection Behavior

- **CLI**: `--profile <name>` flag
- **Editor**: Profile dropdown remembers last used (per-session)
- **First run**: Defaults to first available profile

## Logging

Profile loading logged at `DEBUG` level (enable with verbose flag):
- Vault fetch attempts
- SMTP parameter validation
- Cache invalidation on profile switch
- Filter loading and validation

To see debug logs:
```bash
python src/sendMail.py --profile artscroises --verbose -s "Test" file.html
```

## Troubleshooting

### SMTP Connection Failed

1. Verify vault key in profile config matches stored secrets
2. Check SMTP host/port/credentials in vault
3. Verify network connectivity to SMTP server
4. Check debug logs for specific error: `--verbose`

### Profile Not Found

- Verify profile name in `--profile` flag matches config.yml
- Check config.yml YAML syntax
- Run with `--verbose` to see error details

### Filter Not Applied

1. Check filter criteria references valid schema columns
2. Look for warning messages: "Filter criteria references non-existent column"
3. Re-save filter with valid column names

## Security Considerations

- SMTP credentials stored in Secrets Manager, not config.yml
- Vault access requires authentication (per get-hc-secrets setup)
- Profile switching invalidates cached credentials
- No fallback to stale credentials if vault unreachable
