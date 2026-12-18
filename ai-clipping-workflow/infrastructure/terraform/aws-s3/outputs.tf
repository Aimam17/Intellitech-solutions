output "media_bucket" {
  value = aws_s3_bucket.media.bucket
}

output "app_policy_arn" {
  value = aws_iam_policy.app.arn
}
