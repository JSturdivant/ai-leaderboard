$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \frac{1}{4}$$

**Method: substitution.** Let $u = \sin x$. Then $du = \cos x\,dx$.

The limits change as follows:
- When $x = 0$, $u = \sin 0 = 0$.
- When $x = \pi/2$, $u = \sin(\pi/2) = 1$.

The integral becomes
$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \int_0^1 u^3\,du = \left[\frac{u^4}{4}\right]_0^1 = \frac{1}{4} - 0 = \frac{1}{4}.$$
