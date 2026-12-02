To evaluate the integral $\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx$, we can use the method of **integration by substitution**.

### 1. Substitution
Let $u = \sin(x)$.  
Then, the derivative of $u$ with respect to $x$ is:
$$\frac{du}{dx} = \cos(x) \implies du = \cos(x) \, dx$$

### 2. Change the limits of integration
Since we changed the variable from $x$ to $u$, we must update the boundaries:
*   When $x = 0$, $u = \sin(0) = 0$.
*   When $x = \pi/2$, $u = \sin(\pi/2) = 1$.

### 3. Rewrite and solve the integral
Substitute $u$ and $du$ into the integral:
$$\int_0^1 u^3 \, du$$

Now, use the power rule for integration $\int u^n \, du = \frac{u^{n+1}}{n+1}$:
$$\left[ \frac{u^4}{4} \right]_0^1$$

### 4. Evaluate at the boundaries
$$\left( \frac{1^4}{4} \right) - \left( \frac{0^4}{4} \right) = \frac{1}{4} - 0 = \frac{1}{4}$$

**Final Answer:**
$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx = \frac{1}{4}$$
