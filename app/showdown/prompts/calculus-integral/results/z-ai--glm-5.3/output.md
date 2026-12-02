## Setting Up a Substitution

Let $u = \sin(x)$, so $du = \cos(x)\,dx$.

**Change the limits:**
- When $x = 0$: $u = \sin(0) = 0$
- When $x = \frac{\pi}{2}$: $u = \sin\left(\frac{\pi}{2}\right) = 1$

## Evaluating the Integral

$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \int_0^1 u^3 \,du = \left[\frac{u^4}{4}\right]_0^1 = \frac{1}{4}$$

## Answer

$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \boxed{\frac{1}{4}}$$

**Quick check:** Since $\frac{d}{dx}\left[\frac{\sin^4(x)}{4}\right] = \sin^3(x)\cos(x)$, the antiderivative method gives $\frac{\sin^4(\pi/2)}{4} - \frac{\sin^4(0)}{4} = \frac{1}{4} - 0 = \frac{1}{4}$ ✓
