#!/usr/bin/env bash
# Where each deployment's Terraform state lives: one state file per deployment and environment,
# in the state container. Rehearsals (TF-03, TF-04) use their own keys, never these.

# Prints the name of <deployment>'s state file.
state_key() {
  if [[ "$1" == "bootstrap" ]]; then
    echo "bootstrap.tfstate"
  else
    echo "${TF_VAR_environment:?Missing TF_VAR_environment}/$1.tfstate"
  fi
}
