terraform {
  backend "s3" {
    # Intentionally empty — all values supplied via `backend.hcl` at `terraform init` time.
    # See `make bootstrap`, which generates backend.hcl.
  }
}
