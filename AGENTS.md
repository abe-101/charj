# AGENTS.md

This file provides guidance to agents when working with code in this repository.

# Charj - Credit Card Keep-Alive Service

## Project Overview
A Django-based SaaS application that helps users keep their credit cards active by
charging small amounts on a user-defined schedule. Users choose their own amount
and billing frequency. This prevents credit card accounts from being closed due to
inactivity.

## Tech Stack
- **Backend:** Django (cookiecutter-django template)
- **Payment Processing:** Stripe + dj-stripe
- **Frontend:** Bootstrap 5 + Stripe Elements (JavaScript)
- **Database:** PostgreSQL (via cookiecutter defaults)

## User Flow

### Registration & Onboarding
1. User creates account via Django authentication
2. Stripe Customer object automatically created and linked to user account
3. User directed to dashboard

### Adding Credit Cards
1. User clicks "Add New Card" from dashboard
2. Backend creates Stripe SetupIntent
3. Frontend displays embedded Stripe Elements form
4. User enters card details
5. JavaScript calls `stripe.confirmCardSetup()` (handles 3D Secure authentication)
6. Backend receives authenticated PaymentMethod ID
7. Backend creates subscription with user-selected amount and frequency tied to that specific card
8. User redirected to dashboard with new card listed

### Managing Existing Cards/Subscriptions
1. Dashboard displays list of all cards with:
   - Last 4 digits and card brand
   - Subscription status (active/past_due/canceled)
   - Next billing date
   - Total annual cost summary
2. Single "Manage Subscriptions" button (typically in header or prominent position)
3. Button opens Stripe Customer Portal showing all subscriptions
4. User can:
   - View all subscriptions in one place
   - Update payment methods for any subscription
   - Cancel any subscription
   - View complete payment history
   - Update billing details
5. User returns to dashboard after management
6. Webhooks keep dj-stripe models in sync

## Technical Architecture

### Key Components
- **Custom Views:** Dashboard, Add Card flow (SetupIntent-based)
- **Stripe Integration:** Customer Portal for management, Elements for card collection
- **Webhook Handling:** dj-stripe receives Stripe events (subscription updates,
  payment success/failure)
- **Signal Handlers:** Django signals from dj-stripe for application-specific logic

### Stripe Objects
- **Customer:** One per user
- **PaymentMethod:** One per credit card
- **Subscription:** One per card, annual billing cycle
- **Product/Price:** Dynamic pricing with user-selectable amount and billing frequency

## Benefits of This Approach
- **Security:** PCI-compliant, Stripe handles sensitive card data
- **Low maintenance:** Customer Portal reduces custom code for management features
- **Better UX:** Embedded Elements keeps add-card flow integrated, SetupIntent handles
  authentication upfront
- **Scalability:** dj-stripe keeps local database in sync via webhooks
- **International ready:** SetupIntent handles SCA/3D Secure for global compliance

## Development Setup

This project uses `uv` for dependency management. Virtual environment is at `.venv/`.

Claude Code web sessions are provisioned by `.claude/hooks/session-start.sh`
(libpq headers, Postgres and the `charj` database, `uv sync`). Redis isn't
needed for tests. To run the app in a sandbox rather than only the tests, read
[CLAUDE_CODE_SETUP.md](CLAUDE_CODE_SETUP.md): it covers creating a
login-capable test user, the Stripe API call on login that 500s without
network access, and stubbing blocked CDN scripts for browser-based
verification.

### Running the Development Server

```bash
uv run python manage.py runserver
```

### Creating Superuser

```bash
uv run python manage.py createsuperuser
```

### Database Migrations

```bash
uv run python manage.py makemigrations
uv run python manage.py migrate
```

## Testing & Quality

### Running Tests

```bash
uv run pytest                          # Run all tests
uv run pytest path/to/test_file.py     # Run specific test file
uv run pytest -k test_name             # Run specific test by name
```

### Test Coverage

```bash
uv run coverage run -m pytest
uv run coverage html
uv run open htmlcov/index.html
```

### Type Checking

```bash
uv run mypy charj
```

### Linting & Formatting

```bash
uv run ruff check .                    # Check for issues
uv run ruff check --fix .              # Auto-fix issues
uv run ruff format .                   # Format code
```

### Template Linting

```bash
uv run djlint charj/templates --reformat  # Format templates
uv run djlint charj/templates             # Check templates
```

### Pre-commit Hooks

```bash
pre-commit install          # Install hooks
pre-commit run --all-files  # Run manually
```

## Architecture

### Settings Configuration

Django settings are split across multiple environment-specific files in `config/settings/`:
- `base.py` - Shared settings for all environments
- `local.py` - Development environment (default via `manage.py`)
- `test.py` - Test environment
- `production.py` - Production environment

The `DJANGO_SETTINGS_MODULE` defaults to `config.settings.local`.

### Custom User Model

Uses a custom User model (`charj.users.User`) with email-based authentication instead of username:
- Located in `charj/users/models.py`
- `USERNAME_FIELD = "email"`
- No username, first_name, or last_name fields
- Single `name` CharField for full name

### Authentication

- Uses django-allauth for authentication with MFA support
- Email verification is mandatory (`ACCOUNT_EMAIL_VERIFICATION = "mandatory"`)
- Custom adapters and forms in `charj/users/`
- Login redirect goes to `users:redirect`

### Stripe Integration

- Uses dj-stripe (>= 2.10.3) for Stripe integration
- Stripe customer creation handled via Django signals in `charj/users/signals.py`
- On user login, checks for orphaned Stripe customers and creates new customer if needed
- Configuration in `config/settings/base.py`:
  - `DJSTRIPE_SUBSCRIBER_MODEL = "users.User"`
  - `DJSTRIPE_FOREIGN_KEY_TO_FIELD = "id"`
  - `STRIPE_LIVE_MODE = False` (test mode by default)
- Stripe dashboard accessible at `/djstripe/` (requires djstripe namespace)

### URL Structure

Main URL configuration in `config/urls.py`:
- `/` - Home page
- `/pricing/` - Pricing page
- `/about/` - About page
- `/admin/` - Django admin
- `/users/` - User management URLs
- `/accounts/` - django-allauth authentication URLs
- `/cards/` - Card dashboard and add-card flow (`charj.cards`):
  - `/cards/` - Dashboard listing cards and subscriptions
  - `/cards/add/` - Add card flow (Stripe Elements + SetupIntent)
  - `/cards/customer-portal/` - Redirect to Stripe Customer Portal
- `/djstripe/` - dj-stripe dashboard

### Django Apps

Local apps are in the `charj/` directory:
- `charj.users` - Custom user model and authentication
- `charj.cards` - Core business logic: card dashboard, add-card flow,
  subscription creation, and the dynamic pricing service
- `charj.contrib.sites` - Custom sites migration module

### Templates

Templates are in `charj/templates/`:
- `base.html` - Base template for inheritance
- `pages/` - Static pages (home, about)
- `users/` - User-related templates
- `account/` - django-allauth templates
- Error pages (403.html, 404.html, 500.html, etc.)

### Static Files & Media

- Static files collected to `staticfiles/` in production
- Static source files in `charj/static/`
- Media uploads in `charj/media/`
- WhiteNoise handles static file serving

## Environment Variables

Key environment variables (configured in `.env` file):
- `DATABASE_URL` - PostgreSQL connection string (defaults to `postgres:///charj`)
- `DJANGO_READ_DOT_ENV_FILE` - Set to `True` to read `.env` file
- `STRIPE_TEST_SECRET_KEY` - Stripe test secret key
- `STRIPE_TEST_PUBLIC_KEY` - Stripe test public key
- `STRIPE_PRICE_ID` / `STRIPE_PRODUCT_ID` - Stripe product/price for dynamic pricing
- `STRIPE_MIN_AMOUNT_CENTS` - Minimum charge amount (defaults to `50`, i.e. $0.50 —
  the minimum promised on the marketing pages and Stripe's USD minimum)
- `STRIPE_MAX_AMOUNT_CENTS` - Maximum charge amount (defaults to `100000`, i.e. $1,000)
- `STRIPE_MAX_INTERVAL_COUNT` - Maximum billing interval count (defaults to `36`)
- `REDIS_URL` - Redis connection string (defaults to `redis://localhost:6379/0`)
- `DJANGO_SECRET_KEY` - Django secret key (has default for local dev)
- `DJANGO_DEBUG` - Debug mode flag
- `DJANGO_ACCOUNT_ALLOW_REGISTRATION` - Allow user registration

**Deployment caveat:** the pricing constraints above are env-overridable.
A stale `STRIPE_MIN_AMOUNT_CENTS` set on the production host silently
overrides the code default — check host config vars when changing pricing
limits, and keep them consistent with the marketing copy in
`charj/templates/pages/home.html` and `pricing.html`.

## Email in Development

Mailpit is used for local email testing:
1. Download Mailpit binary to project root
2. Make executable: `chmod +x mailpit`
3. Run: `./mailpit`
4. View emails at http://127.0.0.1:8025/

Email configuration in local settings:
- `EMAIL_HOST = "localhost"`
- `EMAIL_PORT = 2525`

## Code Style

### Python

- Python 3.13 required (`requires-python = "==3.13.*"`)
- Ruff for linting and formatting with extensive rule set
- Force single-line imports (`force-single-line = true`)
- MyPy for type checking with Django plugin
- Migrations and tests excluded from certain checks

### Templates

- djLint for Django template linting/formatting
- Bootstrap 5 for styling (crispy-bootstrap5)
- Max line length: 119 characters
- 2-space indentation

### Bootstrap & Styling

**IMPORTANT:** This project customizes Bootstrap via SCSS for consistency and maintainability.

- **Always prefer Bootstrap classes** over custom CSS whenever possible
- **Customize Bootstrap variables and components** in `charj/static/css/custom-bootstrap.scss`
- **Never use inline `<style>` tags** in templates - add styles to the SCSS file instead
- Bootstrap is compiled via django-compressor with SCSS support
- Custom component classes are defined in `custom-bootstrap.scss` after the Bootstrap import

Example workflow:
1. Use Bootstrap utility classes first (e.g., `.mb-3`, `.text-muted`, `.d-flex`)
2. If custom styling is needed, add it to `custom-bootstrap.scss`
3. Define reusable component classes (e.g., `.card-logo`, `.summary-card`)
4. Override Bootstrap variables before the `@import` statement for global changes

This approach ensures visual consistency across all pages and makes the design system maintainable.

## Important Patterns

### User Signals

The `charj/users/signals.py` file contains critical Stripe customer creation logic that runs on user login. When modifying user authentication flow, ensure this signal continues to work correctly.

### Dynamic Pricing Service

`charj/cards/pricing_service.py` resolves a Stripe Price for any
(amount, interval, interval_count) combination via a three-tier lookup:
local djstripe cache first, then a Stripe API search by `lookup_key`
(format: `{interval}_{interval_count}_{amount_cents}`), then dynamic
creation under `STRIPE_PRODUCT_ID`. All amount/interval validation lives
in `validate_pricing_parameters()` — both the backend subscription flow
and the frontend config served by `AddCardView` read the same
`STRIPE_*` settings, so constraint changes belong in settings, not in
templates or views.

### Settings Pattern

Environment-specific settings import from base: `from .base import *`. Always add new shared settings to `base.py` and override only what's needed in environment files.

### Migration Modules

Custom sites migrations are in `charj/contrib/sites/migrations/` due to `MIGRATION_MODULES` setting. Don't create migrations in the default Django sites app location.

## Testing Configuration

Tests use:
- `--ds=config.settings.test` - Test settings module
- `--reuse-db` - Reuse test database between runs
- `--import-mode=importlib` - Import mode
- Coverage plugin: django_coverage_plugin
- Test files: `tests.py` or `test_*.py`
- Factory Boy for test fixtures

### Testing Convention: Defaults vs Overrides

A test that sets `settings.SOME_SETTING = X` only proves behavior *at X* —
it cannot catch a wrong default in `base.py`. Values the product promises
externally (e.g. the $0.50 minimum advertised on the marketing pages) must
have at least one test that exercises the **unmodified default settings**.
See `test_default_minimum_accepts_fifty_cents` in `charj/cards/tests.py`
for the pattern; this exists because every minimum-amount test once
overrode the setting and a $1.00 default shipped unnoticed.

## General Coding Preferences
- Always prefer simple solutions.
- Avoid duplication: check whether the codebase already has similar code and functionality before writing more.
- Only make changes that are requested, or that you are confident are well understood and related to the request.
- When fixing a bug, exhaust the existing implementation before introducing a new pattern or technology. If you do introduce one, remove the old implementation so there is no duplicate logic.
- Think about what other areas of code a change might affect.
- Keep the codebase clean and organized. Avoid writing scripts to files, especially ones likely to run only once.
- Never add mock data to functions. Mocks belong only in tests or utilities used only by tests.
- Never overwrite the `.env` file without asking first.
- Avoid code comments. Only add one when there is something important a reader can't learn from the code itself.
- Write code that reads top to bottom. Prefer plain `if X: raise Y` / `return Z` over lookup dicts, context managers, or other indirection.
- Keep code inline. Only extract a helper function once the same code has two callers.

## Planning Work
- Start with the behavior the user wants to change or protect. Choose the simplest approach that covers it. Put each independent reason for changing the code in its own commit.
- Keep it lean. Build only what the next milestone needs, and leave everything else out until real usage shows it's needed.
- Work in small PRs, one step at a time. Each PR is reviewed and merged before the next one starts.
- Allow for real-world cases in the design, even when the first version is basic. For example, the same user doing the same thing again later.

## Git Workflow
- All work is done on a new branch and merged through a pull request. Never commit directly to `main`.
- Every commit must be atomic: one logical change that stands on its own.
- History on a feature branch may be rewritten (rebase, squash, reorder, amend) to keep commits atomic before merging.
- Commit messages and PR descriptions explain *why* the change was made, not *what* changed; the diff already shows what.
- Before writing the PR description, review the full branch against its base. Explain the problem, who is affected, and why this approach fits.
- Open PRs with the `open-pr` skill (`.claude/skills/open-pr/`).
- The repo is public, and so are commit messages and PR descriptions. A merged commit message can't be edited, and an edited PR keeps its old text in its history. Keep both free of:
  - User data: names, emails, card brands with last 4 digits, charge amounts or schedules of a real user, and log or Sentry excerpts that contain any of these.
  - Stripe identifiers from live or test accounts: customer, payment method, subscription, price, product and event IDs, and API keys.
  - Production numbers: counts of users, cards, subscriptions, charges or failures; traffic or revenue; per-deploy or per-incident figures.
  - Describe the problem in words ("some renewals fail with a declined card"); if an example helps, make one up.
