.PHONY: build
build:
	uv build
	uv pip install dist/*.tar.gz

.PHONY: workflow
workflow:
	@set -e; \
	db=test.sqlite3; \
	if [ -e "$$db" ] || [ -L "$$db" ]; then \
		printf '%s already exists. Delete it and run the workflow? [y/N] ' "$$db"; \
		if ! IFS= read -r answer; then answer=no; fi; \
		case "$$answer" in \
			y|Y|yes|YES|Yes) rm -- "$$db" ;; \
			*) printf '%s\n' 'Workflow canceled; database left untouched.'; exit 0 ;; \
		esac; \
	fi; \
	uv run prime --log-level DEBUG init -i ../linux -o "$$db" --enable-optimizations; \
	uv run prime --log-level DEBUG commits -i "$$db"; \
	uv run prime --log-level DEBUG trailers -i "$$db"; \
	uv run prime --log-level DEBUG refs -i "$$db"; \
	uv run prime --log-level DEBUG notes -i "$$db" --snapshot-id 1; \
	uv run prime --log-level DEBUG reflogs -i "$$db"; \
	uv run prime --log-level DEBUG mailmap -i "$$db"; \
