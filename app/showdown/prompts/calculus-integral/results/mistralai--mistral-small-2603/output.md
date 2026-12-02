### Understanding the Problem

First, I need to understand what the integral is asking. The integral is from 0 to π/2 of sin³(x)cos(x) with respect to x. So, I need to find the area under the curve of sin³(x)cos(x) from x=0 to x=π/2.

### Initial Thoughts

I recall that integrals involving trigonometric functions can sometimes be simplified using substitution or trigonometric identities. The integrand here is sin³(x)cos(x). It's a product of sin(x) and cos(x), but sin(x) is raised to the third power.

### Strategy: Substitution Method

Looking at the integrand sin³(x)cos(x), I notice that cos(x) is the derivative of sin(x). This reminds me of the substitution method in integration, where if I have a function and its derivative, I can make a substitution to simplify the integral.

Let me denote:
u = sin(x)

Then, the derivative of u with respect to x is:
du/dx = cos(x) → du = cos(x)dx

Looking back at the integral:
∫ sin³(x)cos(x)dx = ∫ sin³(x) * cos(x)dx

But from our substitution, cos(x)dx = du, and sin(x) = u. Therefore, the integral becomes:
∫ u³ du

### Simplifying the Integral

Now, the integral is much simpler:
∫ u³ du = (u⁴)/4 + C

But we need to evaluate this from x=0 to x=π/2. However, our substitution is in terms of u, so we need to change the limits of integration accordingly.

### Changing the Limits of Integration

When x=0:
u = sin(0) = 0

When x=π/2:
u = sin(π/2) = 1

So, the definite integral becomes:
∫ from u=0 to u=1 of u³ du = [u⁴/4] from 0 to 1

### Evaluating the Definite Integral

Now, we can evaluate the antiderivative at the upper and lower limits:
[u⁴/4] from 0 to 1 = (1⁴)/4 - (0⁴)/4 = 1/4 - 0 = 1/4

### Verification

To ensure I didn't make any mistakes, I can think about the integral in terms of the original variable x.

The antiderivative of sin³(x)cos(x) is (sin⁴(x))/4, because the derivative of (sin⁴(x))/4 is sin³(x)cos(x) by the chain rule.

Evaluating this from 0 to π/2:
[sin⁴(π/2)/4] - [sin⁴(0)/4] = (1⁴)/4 - (0⁴)/4 = 1/4 - 0 = 1/4

This matches the result obtained using substitution, which gives me confidence that the answer is correct.

### Alternative Approach: Integration by Parts

Just for thoroughness, I wonder if integration by parts would work here. The formula is:
∫ u dv = uv - ∫ v du

But I'm not sure how to choose u and dv in this case. Let's try:
u = sin³(x) → du = 3sin²(x)cos(x)dx
dv = cos(x)dx → v = sin(x)

Then, the integral becomes:
∫ sin³(x)cos(x)dx = sin⁴(x) - ∫ sin(x)*3sin²(x)cos(x)dx
= sin⁴(x) - 3∫ sin³(x)cos(x)dx

Now, notice that the original integral appears on both sides. Let's denote I = ∫ sin³(x)cos(x)dx.

Then:
I = sin⁴(x) - 3I → 4I = sin⁴(x) → I = sin⁴(x)/4

This matches our previous result. Evaluating from 0 to π/2 gives the same answer.

### Conclusion

Both substitution and integration by parts lead to the same antiderivative, confirming the solution's validity. The integral evaluates to 1/4.

### Final Answer

After careful consideration and verification, the value of the integral is:
\boxed{\dfrac{1}{4}}
