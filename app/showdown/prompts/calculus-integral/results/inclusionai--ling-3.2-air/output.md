## Evaluating the Integral

**Substitution:** Let $u = \sin(x)$, so $du = \cos(x)\,dx$.

**Change of limits:**
- When $x = 0$: $u = \sin(0) = 0$
- When $x = \pi/2$: $u = \sin(\pi/2) = 1$

**Rewrite and evaluate:**

$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \int_0^1 u^3\,du = \frac{u^4}{4}\bigg|_0^1 = \frac{1}{4} - 0 = \boxed{\dfrac{1}{4}}$$
