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

Test all three prices with Razorpay test-mode credentials, including authorization, renewal, cancellation, and switching to a lower-priced plan. Keep webhook secrets and plan IDs specific to the credential environment. **Stop autopay** ends renewal at the end of the current cycle. **Unsubscribe and continue** confirms an immediate cancellation before starting the replacement checkout.

Configure the server's SMTP settings for subscription emails. Schedule `python manage.py send_billing_notices` periodically to retry messages that the mail server could not accept. Activation, renewal, cancellation, and completion notices use verified Razorpay subscription events. ScreenPilot also sends notices when users start a free plan or stop autopay.
