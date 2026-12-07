# ScreenPilot monthly autopay

Use Razorpay Subscriptions to authorize monthly recurring payments. The first billing cycle starts when the customer authorizes checkout. Razorpay sets future charge dates and collects the amount configured for the plan.

| Plan | Monthly amount | Razorpay amount in paise | Sites | Screens |
| --- | ---: | ---: | ---: | ---: |
| Starter | ₹1 | 100 | 1 | 1 |
| Standard | ₹499 | 49,900 | 1 | 2 |
| Business | ₹12,000 | 1,200,000 | Unlimited | Unlimited |

## Backend configuration

Create monthly INR plans using interval 1 in the Razorpay account that serves ScreenPilot. Set the following in the API service environment.

```dotenv
RAZORPAY_KEY_ID=rzp_test_...
RAZORPAY_KEY_SECRET=...
RAZORPAY_STARTER_PLAN_ID=plan_...
RAZORPAY_STANDARD_PLAN_ID=plan_...
RAZORPAY_BUSINESS_PLAN_ID=plan_...
RAZORPAY_WEBHOOK_SECRET=...
```

Configure Razorpay subscription webhooks at `https://screenpilot.bigburry.com/api/RazorpayWebhook`. Enable subscription authentication, activation, charge, pending, halted, paused, resumed, cancelled and completed events. The API verifies the webhook signature and retrieves the subscription from Razorpay before updating account access.

Test all three prices with Razorpay test-mode credentials, including authorization, renewal and cancellation. Keep webhook secrets and plan IDs specific to the credential environment. Paid checkout uses a hosted Razorpay link and the provider's 120-cycle subscription schedule. Cancellation stops renewal at the end of the current cycle. Existing zero-price accounts keep their legacy access until they authorize a new plan.
