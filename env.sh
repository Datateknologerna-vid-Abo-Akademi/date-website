#!/usr/bin/env bash

if [ -n "${BASH_SOURCE[0]:-}" ]; then
    DATE_WEBSITE_SOURCE="${BASH_SOURCE[0]}"
elif [ -n "${ZSH_VERSION:-}" ]; then
    DATE_WEBSITE_SOURCE="${(%):-%x}"
else
    DATE_WEBSITE_SOURCE="$0"
fi

DATE_WEBSITE_DIR="${DATE_WEBSITE_DIR:-$(cd "$(dirname "$DATE_WEBSITE_SOURCE")" && pwd)}"

if [ -n "${1:-}" ]; then
    echo "Usage: source env.sh" >&2
    echo "COMPOSE_FILE in .env selects the stack; env.sh only registers helper aliases." >&2
    return 1 2>/dev/null || exit 1
fi

unalias date date-manage date-migrate date-makemigrations date-collectstatic \
    date-cleaninit date-stop date-start date-start-detached date-rebuild \
    date-rebuild-detached date-build date-createsuperuser \
    date-pull date-seed-gallery date-seed-gallery-clear date-all date-all-manage \
    date-all-start date-all-rebuild date-all-stop date-all-cleaninit \
    date-all-seed-gallery date-all-seed-gallery-clear date-all-isolated \
    date-all-isolated-start date-all-isolated-rebuild date-all-isolated-stop \
    date-all-isolated-cleaninit date-all-isolated-start-variant \
    date-all-isolated-manage date-backup date-restore date-sync-dev-env \
    date-sync-prod-env date-setup 2>/dev/null || true

# Resolve the checkout to operate on. This lets globally installed helpers
# follow the current working directory while still having DATE_WEBSITE_DIR as a
# fallback when run outside any checkout.
_date_website_project_dir() {
    local dir
    dir="$PWD"

    while [ "$dir" != "/" ]; do
        if [ -f "$dir/env.sh" ] && [ -f "$dir/docker-compose.yml" ] && [ -f "$dir/manage.py" ]; then
            printf '%s\n' "$dir"
            return 0
        fi
        dir="$(dirname "$dir")"
    done

    if [ -n "${DATE_WEBSITE_DIR:-}" ] && [ -d "$DATE_WEBSITE_DIR" ]; then
        printf '%s\n' "$DATE_WEBSITE_DIR"
        return 0
    fi

    echo "Could not find a date-website checkout. cd into one or set DATE_WEBSITE_DIR." >&2
    return 1
}

date() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    docker compose --project-directory "$project_dir" "$@"
}

date-manage() {
    date run --rm web python /code/manage.py "$@"
}

date-migrate() {
    date-manage migrate --noinput "$@"
}

date-makemigrations() {
    date-manage makemigrations "$@"
}

date-collectstatic() {
    date-manage collectstatic "$@"
}

date-cleaninit() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    "$project_dir/scripts/clean_init.sh" "$@"
}

date-stop() {
    date down "$@"
}

_date_compose_file() {
    local project_dir="$1"
    if [ -n "${COMPOSE_FILE:-}" ]; then
        printf '%s\n' "$COMPOSE_FILE"
        return 0
    fi
    [ -f "$project_dir/.env" ] || return 0
    grep -E '^COMPOSE_FILE=' "$project_dir/.env" | tail -1 | cut -d= -f2- | tr -d "\"'"
}

_date_is_prod_stack() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return 1
    [[ "$(_date_compose_file "$project_dir")" == *prod* ]]
}

date-start() {
    if _date_is_prod_stack; then
        date up --pull always "$@"
    else
        date up "$@"
    fi
}

date-start-detached() {
    if _date_is_prod_stack; then
        date up -d --pull always "$@"
    else
        date up -d "$@"
    fi
}

# Rebuild images and start the stack. Needed after pyproject.toml, uv.lock,
# or Dockerfile changes; the source bind mount covers ordinary code edits.
date-rebuild() {
    if _date_is_prod_stack; then
        date up --pull always "$@"
    else
        date up --build "$@"
    fi
}

date-rebuild-detached() {
    if _date_is_prod_stack; then
        date up -d --pull always "$@"
    else
        date up -d --build "$@"
    fi
}

# Build images without starting the stack.
date-build() {
    date build "$@"
}

date-createsuperuser() {
    date-manage createsuperuser "$@"
}

date-pull() {
    date pull "$@"
}

date-seed-gallery() {
    date-manage seed_gallery "$@"
}

date-seed-gallery-clear() {
    date-manage seed_gallery --clear "$@"
}

date-all() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    docker compose --project-directory "$project_dir" -f "$project_dir/docker-compose.dev-all.yml" "$@"
}

date-all-manage() {
    date-all run --rm web python /code/manage.py "$@"
}

date-all-start() {
    date-all up "$@"
}

# Rebuild dev-all images and start all containers; needed after dependency or
# Dockerfile changes.
date-all-rebuild() {
    date-all up --build "$@"
}

date-all-stop() {
    date-all down "$@"
}

date-all-cleaninit() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    COMPOSE_FILE_PATH="docker-compose.dev-all.yml" "$project_dir/scripts/clean_init.sh" "$@"
}

date-all-seed-gallery() {
    date-all-manage seed_gallery "$@"
}

date-all-seed-gallery-clear() {
    date-all-manage seed_gallery --clear "$@"
}

date-all-isolated() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    docker compose --project-directory "$project_dir" \
        -f "$project_dir/docker-compose.dev-all.yml" \
        -f "$project_dir/docker-compose.dev-all-isolated.yml" "$@"
}

_date_all_variants() {
    printf '%s\n' "date kk biocum pulterit sf impuls hf"
}

_date_all_service_for() {
    if [ "$1" = "date" ]; then
        printf '%s\n' web
    else
        printf 'web-%s\n' "$1"
    fi
}

_date_all_validate_variant() {
    case "$1" in
        date|kk|biocum|pulterit|sf|impuls|hf) ;;
        *)
            echo "unknown variant: $1 (supported: $(_date_all_variants))" >&2
            return 1
            ;;
    esac
}

# Start all variants with separate databases and Redis logical databases.
date-all-isolated-start() {
    date-all-isolated --profile all up "$@"
}

date-all-isolated-rebuild() {
    date-all-isolated --profile all up --build "$@"
}

# Start one isolated association: date-all-isolated-start-variant kk
date-all-isolated-start-variant() {
    [ $# -ge 1 ] || { echo "usage: date-all-isolated-start-variant <variant>" >&2; return 1; }
    local variant="$1"
    _date_all_validate_variant "$variant" || return
    shift
    date-all-isolated --profile "$variant" up "$@"
}

# Manage one isolated association: date-all-isolated-manage kk <cmd>
date-all-isolated-manage() {
    [ $# -ge 2 ] || { echo "usage: date-all-isolated-manage <variant> <cmd> [args...]" >&2; return 1; }
    local variant="$1"
    _date_all_validate_variant "$variant" || return
    shift
    date-all-isolated --profile "$variant" run --rm "$(_date_all_service_for "$variant")" python /code/manage.py "$@"
}

date-all-isolated-stop() {
    date-all-isolated down "$@"
}

# Reset the isolated DaTe database to the shared fixture set.
date-all-isolated-cleaninit() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    COMPOSE_FILE_PATH="docker-compose.dev-all.yml" \
        COMPOSE_OVERRIDE_PATH="docker-compose.dev-all-isolated.yml" \
        COMPOSE_PROFILES="date" DATABASE="date" \
        "$project_dir/scripts/clean_init.sh" "$@"
}

date-backup() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    "$project_dir/scripts/backup_postgres.sh" "$@"
}

date-restore() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    "$project_dir/scripts/restore_postgres.sh" "$@"
}

date-sync-dev-env() {
    local project_dir
    local env_file
    project_dir="$(_date_website_project_dir)" || return
    env_file="$project_dir/.env"

    if [ -f "$env_file" ] && [ "${DATE_FORCE_DEV_ENV_SYNC:-}" != "1" ]; then
        if grep -Eq '^[[:space:]]*COMPOSE_FILE=["'\'']?docker-compose\.prod\.yml|^[[:space:]]*DATE_DEVELOP=["'\'']?[Ff]alse|^[[:space:]]*DATE_DEBUG=["'\'']?[Ff]alse|^[[:space:]]*UNFOLD_ENVIRONMENT_LABEL=["'\'']?Production' "$env_file"; then
            echo "Refusing to sync development env over a production-looking .env." >&2
            echo "Use date-sync-prod-env for production, or set DATE_FORCE_DEV_ENV_SYNC=1 to override." >&2
            return 1
        fi
    fi

    "$project_dir/scripts/sync_env_from_template.sh" "$@" "$project_dir/.env.example" "$project_dir/.env"
}

date-sync-prod-env() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    "$project_dir/scripts/sync_env_from_template.sh" "$@" "$project_dir/.env.prod.example" "$project_dir/.env"
}

date-setup() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return

    if [ ! -f "$project_dir/.env" ]; then
        cp "$project_dir/.env.example" "$project_dir/.env"
        echo "Created .env from .env.example — edit it before continuing."
    else
        echo ".env already exists, skipping."
    fi

    git -C "$project_dir" config core.hooksPath .githooks
    echo "Git hooks installed."

    "$project_dir/scripts/clean_init.sh" --yes

    echo "Run 'date-start' or 'date-start-detached' to start the stack."
}

date-test() {
    local project_dir
    project_dir="$(_date_website_project_dir)" || return
    # Test settings use in-memory SQLite/Channels/cache, so skip database and
    # Redis service startup entirely. Use `uv run python manage.py test` for an
    # even faster native loop; this alias is the container parity path.
    docker compose --project-directory "$project_dir" run --rm --no-deps -e TEST=1 web python /code/manage.py test "$@"
}
