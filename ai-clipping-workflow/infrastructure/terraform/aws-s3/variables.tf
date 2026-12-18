variable "region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "pilot"
}

variable "retain_raw_days" {
  type    = number
  default = 7
}

variable "retain_intermediate_days" {
  type    = number
  default = 2
}

variable "retain_output_days" {
  type    = number
  default = 90
}
